"""用例、导入导出、图片和执行总结领域。

本模块是用例数据的业务层，主要流程如下：

* 读取用例时按版本、筛选条件和排序值分页，并同时返回当前版本列配置及
  合并关系；
* 保存用例时只更新请求中对应的系统列或自定义列，图片本体写入 MySQL，
  富文本中的图片标记保存图片 ID；
* 插入、复制、剪切、删除和排序后统一重排 ``sort_order`` 与用例编号，
  并同步维护合并单元格关系；
* Excel 导入导出、执行结果统计、总结和图片接口都以当前项目/版本为边界。

前端只负责展示和交互，真正的数据校验、权限校验、版本隔离和图片持久化
都在这里完成。
"""
import os
import io
import json
import base64
import csv
import html
import mimetypes
import re
import posixpath
import logging
import sys
import threading
import time
import unicodedata
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED
from xml.etree import ElementTree as ET
from datetime import datetime, date, time as datetime_time
from logging.handlers import RotatingFileHandler

from flask import Blueprint, current_app, request, jsonify, send_file, render_template, session
from flask.logging import default_handler
from sqlalchemy import create_engine, text
from werkzeug.utils import secure_filename
from werkzeug.security import check_password_hash, generate_password_hash
import openpyxl
from PIL import Image as PILImage
from PIL import ImageDraw as PILImageDraw
from PIL import ImageFont as PILImageFont
from openpyxl import Workbook
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
from openpyxl.drawing.xdr import XDRPositiveSize2D
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.units import pixels_to_EMU
from openpyxl.worksheet.cell_range import CellRange

import config
from models import (
    db, Project, Version, CustomColumn, TestCase, CaseImage, CaseMerge,
    Requirement, RequirementImage, RequirementFile, SummarySection, SummarySectionImage,
    Role, User, SYSTEM_COLUMNS, STATUS_LIST, PRIORITY_DISPLAY_MODES,
    normalize_case_image_markup,
)


from .core import (
    current_data_scope, current_user, init_system_columns,
    normalize_row_height, project_is_accessible, query_version_columns,
)

bp = Blueprint('cases', __name__)

def _case_display_sort_key(case):
    """兼容历史 sort_order 为空的数据，并保持列表当前可见顺序。"""
    if case.sort_order is None:
        return (1, case.id or 0, case.id or 0)
    return (0, case.sort_order, case.id or 0)


def logical_case_groups(project_id, version_id, cases=None):
    """按标题合并范围返回逻辑用例分组。

    Excel 中把一条用例的步骤拆成多行后，页面会通过合并“标题”把这些
    物理行标识为同一条逻辑用例。没有标题合并的版本仍按单行计算，避免
    影响正常格式导入的数据。
    """
    if cases is None:
        cases = TestCase.query.filter_by(
            project_id=project_id, version_id=version_id
        ).all()
    ordered_cases = sorted(cases, key=_case_display_sort_key)
    case_by_id = {case.id: case for case in ordered_cases}
    positions = {case.id: index for index, case in enumerate(ordered_cases)}
    merge_members = {}
    title_merges = CaseMerge.query.filter_by(
        project_id=project_id, version_id=version_id, column_key='title'
    ).all()
    for merge in title_merges:
        member_ids = [case_id for case_id in merge.get_case_ids()
                      if case_id in positions]
        if len(member_ids) < 2:
            continue
        member_ids.sort(key=positions.get)
        # 一个用例只能属于一个标题分组；异常重叠数据按先出现的合并保留。
        if any(case_id in merge_members for case_id in member_ids):
            continue
        for case_id in member_ids:
            merge_members[case_id] = member_ids

    groups = []
    seen = set()
    for case in ordered_cases:
        if case.id in seen:
            continue
        member_ids = merge_members.get(case.id, [case.id])
        group = [case_by_id[case_id] for case_id in member_ids
                 if case_id in case_by_id and case_id not in seen]
        if not group:
            continue
        groups.append(group)
        seen.update(item.id for item in group)
    return groups


def normalize_case_order(project_id, version_id, reset_numbers=False):
    """按当前列表顺序补齐行排序；插入后可同时重排用例编号。"""
    cases = TestCase.query.filter_by(project_id=project_id, version_id=version_id).all()
    cases.sort(key=_case_display_sort_key)
    for index, case in enumerate(cases, start=1):
        case.sort_order = index * 1000
    if reset_numbers:
        for index, group in enumerate(logical_case_groups(project_id, version_id, cases), start=1):
            for case in group:
                case.case_no = str(index)
    return cases


def ensure_case_numbers(project_id, version_id, cases=None):
    """按逻辑用例顺序校正编号；标题合并组只计为一条。"""
    if cases is None:
        cases = normalize_case_order(project_id, version_id)
    else:
        cases = sorted(cases, key=_case_display_sort_key)
    groups = logical_case_groups(project_id, version_id, cases)
    expected = [str(index) for index in range(1, len(groups) + 1)]
    current = [str(group[0].case_no or '') for group in groups]
    if current == expected:
        return False
    for group, case_no in zip(groups, expected):
        for case in group:
            case.case_no = case_no
    return True


def normalize_case_merges(project_id, version_id, cases=None):
    """修复插入行落在纵向合并区域中却未写入合并关系的历史数据。"""
    if cases is None:
        cases = TestCase.query.filter_by(project_id=project_id, version_id=version_id).all()
        cases.sort(key=_case_display_sort_key)
    positions = {case.id: index for index, case in enumerate(cases)}
    changed = False
    merges = CaseMerge.query.filter_by(project_id=project_id, version_id=version_id).all()
    for merge in merges:
        # 用例编号必须逐行显示并按真实用例数量连续编号。历史导入的
        # 编号合并只影响显示，不影响用例数据，直接清理其合并记录。
        if merge.column_key == 'case_no':
            db.session.delete(merge)
            changed = True
            continue
        member_ids = [case_id for case_id in merge.get_case_ids() if case_id in positions]
        if len(member_ids) < 2:
            continue
        start = min(positions[case_id] for case_id in member_ids)
        end = max(positions[case_id] for case_id in member_ids)
        expected_ids = [case.id for case in cases[start:end + 1]]
        if expected_ids != member_ids:
            merge.set_case_ids(expected_ids)
            changed = True
    return changed


def compute_sort_orders(project_id, version_id, target_id=None, position=None, count=1):
    """根据插入目标计算新行的 sort_order 列表（递增）。"""
    # 老数据可能没有 sort_order。先按原有列表顺序补齐，避免 None 参与算术运算，
    # 也让连续插入不会因为间隔耗尽而产生大量相同排序值。
    cases = normalize_case_order(project_id, version_id)
    n = max(1, count)
    if not cases:
        return [1000 * (i + 1) for i in range(n)]

    if not target_id or position not in ('above', 'below'):
        # 默认在顶部插入
        base = cases[0].sort_order
        return [base - (n - i) * 1000 for i in range(n)]

    idx = next((i for i, c in enumerate(cases) if c.id == target_id), -1)
    if idx < 0:
        base = cases[-1].sort_order
        return [base + (i + 1) * 1000 for i in range(n)]

    if position == 'above':
        prev_order = cases[idx - 1].sort_order if idx > 0 else None
        next_order = cases[idx].sort_order
        if prev_order is None:
            step = 1000
            start = next_order - (n + 1) * 1000
        else:
            gap = next_order - prev_order
            step = max(1, gap // (n + 1))
            start = prev_order
    else:  # below
        prev_order = cases[idx].sort_order
        next_order = cases[idx + 1].sort_order if idx + 1 < len(cases) else None
        if next_order is None:
            step = 1000
            start = prev_order
        else:
            gap = next_order - prev_order
            step = max(1, gap // (n + 1))
            start = prev_order

    return [start + step * (i + 1) for i in range(n)]


def normalize_merge_insert_target(project_id, version_id, target_id=None,
                                  position=None):
    """把合并区域内的插入点调整到整个合并块的边界。

    合并单元格不能被一条普通输入行从中间截断。用户在合并区域中的
    任意行选择“上方/下方插入”时，分别落到合并块首行上方或末行下方，
    这样新增后原有的 rowspan 和合并关系都能保持完整。
    """
    if target_id is None or position not in ('above', 'below'):
        return target_id, position

    cases = TestCase.query.filter_by(
        project_id=project_id, version_id=version_id
    ).all()
    cases.sort(key=_case_display_sort_key)
    positions = {case.id: index for index, case in enumerate(cases)}
    target_index = positions.get(target_id)
    if target_index is None:
        return target_id, position

    boundary_index = target_index
    merges = CaseMerge.query.filter_by(
        project_id=project_id, version_id=version_id
    ).all()
    for merge in merges:
        member_positions = [
            positions[case_id] for case_id in merge.get_case_ids()
            if case_id in positions
        ]
        if len(member_positions) < 2 or target_index not in member_positions:
            continue
        if position == 'above':
            boundary_index = min(boundary_index, min(member_positions))
        else:
            boundary_index = max(boundary_index, max(member_positions))

    return cases[boundary_index].id, position


# ------------------- 用例 -------------------
@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/cases', methods=['GET'])
def get_cases(project_id, version_id):
    page = request.args.get('page', 1, type=int)
    page_size = request.args.get('page_size', 100, type=int)
    if page_size not in [20, 50, 100, 200, 300]:
        page_size = 100
    keyword = (request.args.get('keyword', '') or '').strip()
    status_filter = (request.args.get('status', '') or '').strip()
    status_filters = [value for value in status_filter.split(',') if value in STATUS_LIST]

    init_system_columns(project_id, version_id)
    all_cases = TestCase.query.filter_by(project_id=project_id, version_id=version_id).all()
    if any(case.sort_order in (None, 0) for case in all_cases):
        all_cases = normalize_case_order(project_id, version_id)
    else:
        all_cases.sort(key=_case_display_sort_key)
    merges_changed = normalize_case_merges(project_id, version_id, all_cases)
    if merges_changed:
        db.session.flush()
    if merges_changed or ensure_case_numbers(project_id, version_id, all_cases):
        db.session.commit()
    query = TestCase.query.filter_by(project_id=project_id, version_id=version_id)
    if status_filters:
        status_conditions = []
        ordinary_statuses = [value for value in status_filters if value != '未执行']
        if ordinary_statuses:
            status_conditions.append(TestCase.status.in_(ordinary_statuses))
        if '未执行' in status_filters:
            # 历史导入数据可能把未执行保存为空字符串；页面显示时虽已
            # 兜底为“未执行”，查询也必须采用同一套语义。
            status_conditions.append(db.or_(
                TestCase.status == '未执行',
                TestCase.status == '',
                TestCase.status.is_(None),
            ))
        query = query.filter(db.or_(*status_conditions))
    if keyword:
        # 支持多个关键词，要求每个关键词都能在当前用例的任意字段中找到；
        # 同时覆盖系统字段和自定义字段，避免搜索结果过窄。
        searchable_fields = (
            TestCase.case_no,
            TestCase.module,
            TestCase.title,
            TestCase.precondition,
            TestCase.steps,
            TestCase.expected_result,
            TestCase.priority,
            TestCase.status,
            TestCase.remark,
            TestCase.custom_fields,
        )
        keywords = [part for part in re.split(r'\s+', keyword) if part]
        for part in keywords:
            query = query.filter(db.or_(*[
                field.contains(part, autoescape=True) for field in searchable_fields
            ]))

    total = query.count()
    cases = query.order_by(TestCase.sort_order.asc(), TestCase.id.asc()).offset((page - 1) * page_size).limit(page_size).all()
    columns = query_version_columns(project_id, version_id)
    columns_dict = [c.to_dict() for c in columns]
    merges = CaseMerge.query.filter_by(project_id=project_id, version_id=version_id).all()
    all_cases_by_id = {case.id: case for case in all_cases}
    system_column_keys = {column.key for column in columns if column.is_system}
    merge_data = []
    for merge in merges:
        item = merge.to_dict()
        # 合并单元格可能跨分页，前端仅凭当前页数据无法拼接完整内容。
        # 随合并关系返回各成员原始值，避免合并后只显示首行内容。
        values = {}
        for case_id in merge.get_case_ids():
            case = all_cases_by_id.get(case_id)
            if not case:
                continue
            if merge.column_key in system_column_keys:
                value = getattr(case, merge.column_key, '')
            else:
                value = case.get_custom_fields().get(merge.column_key, '')
            values[str(case_id)] = value or ''
        item['values'] = values
        merge_data.append(item)

    data = {
        'total': total,
        'page': page,
        'page_size': page_size,
        'columns': columns_dict,
        'cases': [
            dict(
                c.to_dict(columns_dict),
                status=normalize_status(case_status_value(c)),
                status_cleared=title_has_strikethrough(c.title),
            )
            for c in cases
        ],
        'merges': merge_data
    }
    return jsonify({'success': True, 'data': data})


def rich_value_to_excel_text(value):
    """把备注/富文本字段转换为 Excel 可读文本，并保留图片占位符。"""
    raw = str(value or '')
    if not raw:
        return ''
    if not re.search(r'<(?:img|br|div|p|s|strike|del|font|b|strong|i|em|u|span)\b', raw, re.IGNORECASE):
        return html.unescape(raw)
    text_value = re.sub(r'<img\b[^>]*>', '[图片]', raw, flags=re.IGNORECASE)
    text_value = re.sub(r'<br\s*/?>', '\n', text_value, flags=re.IGNORECASE)
    text_value = re.sub(r'</(?:div|p|li)>', '\n', text_value, flags=re.IGNORECASE)
    text_value = re.sub(r'<[^>]+>', '', text_value)
    return html.unescape(text_value).strip()


def export_column_value(case, column):
    if column.is_system:
        if column.key == 'status':
            return case_status_value(case)
        return getattr(case, column.key, '')
    return (case.get_custom_fields() or {}).get(column.key, '')


def export_sheet_title(name):
    title = re.sub(r'[\\/*?:\[\]]', '_', str(name or '')).strip()[:31]
    return title or '用例列表'


def add_excel_image_in_cell(worksheet, image_data, row_index, column_index, image_index):
    """将图片以单元格锚点方式放入主表对应单元格。"""
    embedded = ExcelImage(io.BytesIO(bytes(image_data)))
    max_width, max_height = 96, 70
    scale = min(max_width / embedded.width, max_height / embedded.height, 1)
    width = max(1, int(embedded.width * scale))
    height = max(1, int(embedded.height * scale))
    column_offset = (image_index % 2) * 102 + 4
    row_offset = (image_index // 2) * 78 + 4
    embedded.width = width
    embedded.height = height
    embedded.anchor = OneCellAnchor(
        _from=AnchorMarker(
            col=column_index - 1,
            colOff=pixels_to_EMU(column_offset),
            row=row_index - 1,
            rowOff=pixels_to_EMU(row_offset),
        ),
        ext=XDRPositiveSize2D(cx=pixels_to_EMU(width), cy=pixels_to_EMU(height)),
    )
    worksheet.add_image(embedded)


def append_version_worksheet(workbook, version, columns, cases, merges, worksheet=None):
    """将一个版本写入工作簿，供单版本和整项目导出共用。"""
    worksheet = worksheet or workbook.create_sheet()
    base_title = export_sheet_title(version.version_name)
    if base_title == '图片附件':
        base_title = '用例列表'
    used_titles = {sheet.title for sheet in workbook.worksheets if sheet is not worksheet}
    sheet_title = base_title
    suffix = 2
    while sheet_title in used_titles:
        suffix_text = f'_{suffix}'
        sheet_title = f'{base_title[:31 - len(suffix_text)]}{suffix_text}'
        suffix += 1
    worksheet.title = sheet_title
    worksheet.freeze_panes = 'A2'
    worksheet.sheet_view.showGridLines = False

    header_fill = PatternFill('solid', fgColor='409EFF')
    header_font = Font(name='Microsoft YaHei', size=11, bold=True, color='FFFFFF')
    body_font = Font(name='Microsoft YaHei', size=10, color='1F2937')
    strike_font = Font(name='Microsoft YaHei', size=10, color='1F2937', strike=True)
    border = Border(
        left=Side(style='thin', color='D9E2F3'),
        right=Side(style='thin', color='D9E2F3'),
        top=Side(style='thin', color='D9E2F3'),
        bottom=Side(style='thin', color='D9E2F3'),
    )
    status_colors = {
        '通过': '67C23A', '失败': 'F56C6C', '未执行': '909399',
        '阻塞': 'E6A23C', '跳过': '409EFF',
    }

    for column_index, column in enumerate(columns, start=1):
        header = worksheet.cell(row=1, column=column_index, value=column.name)
        header.fill = header_fill
        header.font = header_font
        header.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        header.border = border
        worksheet.column_dimensions[get_column_letter(column_index)].width = max(
            10, min(60, round((column.width or 120) / 7, 1))
        )
    worksheet.row_dimensions[1].height = 28

    case_row_map = {}
    column_index_map = {column.key: index for index, column in enumerate(columns, start=1)}
    image_column_index = column_index_map.get('remark') or (len(columns) if columns else None)
    for row_index, case in enumerate(cases, start=2):
        case_row_map[case.id] = row_index
        images = [image for image in case.images if image.image_data]
        for column_index, column in enumerate(columns, start=1):
            raw_value = export_column_value(case, column)
            cell_value = rich_value_to_excel_text(raw_value)
            if column.key == 'remark' and images:
                cell_value = re.sub(r'\[图片\]', '', cell_value).strip()
            cell = worksheet.cell(row=row_index, column=column_index, value=cell_value)
            cell.border = border
            horizontal = column.text_align if column.text_align in {'left', 'center', 'right'} else 'left'
            cell.alignment = Alignment(horizontal=horizontal, vertical='top', wrap_text=True)
            cell.font = strike_font if re.search(
                r'<(?:s|strike|del)\b', str(raw_value or ''), re.IGNORECASE
            ) else body_font
            if column.key == 'status':
                cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
                cell.font = Font(
                    name='Microsoft YaHei', size=10,
                    color=status_colors.get(normalize_status(raw_value), '1F2937'),
                )
        saved_height = max(24, min(360, int(case.row_height or 36))) * 0.75
        image_height = 78 * ((len(images) + 1) // 2) if images else 0
        worksheet.row_dimensions[row_index].height = max(18, min(270, max(saved_height, image_height)))
        if image_column_index:
            for image_index, image in enumerate(images):
                try:
                    add_excel_image_in_cell(
                        worksheet, image.image_data, row_index, image_column_index, image_index
                    )
                except Exception:
                    continue

    if cases and columns:
        worksheet.auto_filter.ref = f'A1:{get_column_letter(len(columns))}{len(cases) + 1}'
    for merge in merges:
        if merge.column_key == 'case_no':
            continue
        rows = [case_row_map[case_id] for case_id in merge.get_case_ids() if case_id in case_row_map]
        column_index = column_index_map.get(merge.column_key)
        if not column_index or len(rows) < 2:
            continue
        start_row, end_row = min(rows), max(rows)
        if sorted(rows) != list(range(start_row, end_row + 1)):
            continue
        worksheet.merge_cells(
            start_row=start_row, start_column=column_index,
            end_row=end_row, end_column=column_index,
        )
        worksheet.cell(row=start_row, column=column_index).alignment = Alignment(
            horizontal='center', vertical='center', wrap_text=True
        )
    return worksheet


def make_version_export_workbook(version, case_ids=None):
    init_system_columns(version.project_id, version.id)
    columns = [column for column in query_version_columns(version.project_id, version.id) if column.is_visible]
    query = TestCase.query.filter_by(project_id=version.project_id, version_id=version.id)
    if case_ids is not None:
        query = query.filter(TestCase.id.in_(case_ids))
    cases = query.order_by(TestCase.sort_order.asc(), TestCase.id.asc()).all()
    merges = CaseMerge.query.filter_by(project_id=version.project_id, version_id=version.id).all()
    workbook = Workbook()
    append_version_worksheet(workbook, version, columns, cases, merges, workbook.active)
    return workbook, len(cases)


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/export', methods=['GET'])
def export_version_excel(project_id, version_id):
    """导出当前版本，可通过 case_ids 只导出勾选的用例。"""
    version = Version.query.filter_by(id=version_id, project_id=project_id).first()
    project = db.session.get(Project, project_id)
    if not version or not project:
        return jsonify({'success': False, 'message': '项目或版本不存在'}), 404
    raw_ids = request.args.get('case_ids', '').strip()
    case_ids = None
    if raw_ids:
        try:
            case_ids = list(dict.fromkeys(int(value) for value in raw_ids.split(',') if value.strip()))
        except ValueError:
            return jsonify({'success': False, 'message': '用例选择参数无效'}), 400
    workbook, case_count = make_version_export_workbook(version, case_ids)
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    suffix = '选中用例' if case_ids is not None else '用例'
    return send_file(
        output,
        as_attachment=True,
        download_name=f'{project.name}_{version.version_name}_{suffix}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


@bp.route('/api/projects/<int:project_id>/export', methods=['GET'])
def export_project_excel(project_id):
    """将当前账号可见项目的全部版本导出到一个 Excel 工作簿。"""
    project = db.session.get(Project, project_id)
    if not project:
        return jsonify({'success': False, 'message': '项目不存在'}), 404
    versions = Version.query.filter_by(project_id=project_id).order_by(
        Version.sort_order.asc(), Version.id.asc()
    ).all()
    workbook = Workbook()
    if versions:
        for index, version in enumerate(versions):
            init_system_columns(project_id, version.id)
            columns = [column for column in query_version_columns(project_id, version.id) if column.is_visible]
            cases = TestCase.query.filter_by(project_id=project_id, version_id=version.id).order_by(
                TestCase.sort_order.asc(), TestCase.id.asc()
            ).all()
            merges = CaseMerge.query.filter_by(project_id=project_id, version_id=version.id).all()
            sheet = workbook.active if index == 0 else workbook.create_sheet()
            append_version_worksheet(workbook, version, columns, cases, merges, sheet)
    else:
        workbook.active.title = '项目用例'
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name=f'{project.name}_全部用例.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/cases/reset-numbers', methods=['POST'])
def reset_case_numbers(project_id, version_id):
    """按当前列表顺序将一个版本内的用例编号重排为 1..n。"""
    version = Version.query.filter_by(id=version_id, project_id=project_id).first()
    if not version:
        return jsonify({'success': False, 'message': '项目或版本不存在'}), 404

    cases = normalize_case_order(project_id, version_id, reset_numbers=True)
    db.session.commit()
    return jsonify({'success': True, 'data': {'reset': len(cases)}})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/reset-status', methods=['POST'])
def reset_case_status(project_id, version_id):
    """按指定执行结果重置用例；不传状态时重置当前版本全部用例。"""
    version = Version.query.filter_by(id=version_id, project_id=project_id).first()
    if not version:
        return jsonify({'success': False, 'message': '项目或版本不存在'}), 404
    data = request.get_json(silent=True) or {}
    raw_statuses = data.get('statuses')
    if raw_statuses is None or raw_statuses == []:
        statuses = []
        cases = TestCase.query.filter_by(
            project_id=project_id, version_id=version_id
        ).all()
    elif isinstance(raw_statuses, list):
        statuses = [str(status).strip() for status in raw_statuses if str(status).strip()]
        invalid = [status for status in statuses if status not in STATUS_LIST]
        if invalid:
            return jsonify({'success': False, 'message': '执行结果筛选值无效'}), 400
        cases = TestCase.query.filter(
            TestCase.project_id == project_id,
            TestCase.version_id == version_id,
            TestCase.status.in_(statuses),
        ).all()
    else:
        return jsonify({'success': False, 'message': '执行结果筛选值格式无效'}), 400
    for case in cases:
        case.status = '' if title_has_strikethrough(case.title) else '未执行'
    db.session.commit()
    return jsonify({'success': True, 'data': {'reset': len(cases), 'statuses': statuses}})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/columns/<int:column_id>/clear', methods=['POST'])
def clear_case_column(project_id, version_id, column_id):
    """清空当前项目当前版本中指定列的内容。"""
    version = Version.query.filter_by(id=version_id, project_id=project_id).first()
    if not version:
        return jsonify({'success': False, 'message': '项目或版本不存在'}), 404
    column = CustomColumn.query.filter_by(
        id=column_id, project_id=project_id, version_id=version_id
    ).first()
    if not column:
        return jsonify({'success': False, 'message': '当前版本的列不存在'}), 404
    if column.key == 'case_no':
        return jsonify({'success': False, 'message': '用例编号请使用“重置编号”功能'}), 400
    if column.key == 'status':
        return jsonify({'success': False, 'message': '执行结果请使用“重置测试结果”功能'}), 400

    cases = TestCase.query.filter_by(project_id=project_id, version_id=version_id).all()
    for case in cases:
        if column.is_system:
            setattr(case, column.key, '')
        else:
            custom = case.get_custom_fields()
            if column.key in custom:
                custom[column.key] = ''
                case.set_custom_fields(custom)
    db.session.commit()
    return jsonify({'success': True, 'data': {'cleared': len(cases), 'column_id': column.id}})


@bp.route('/api/cases', methods=['POST'])
def create_case():
    data = request.json or {}
    project_id = data.get('project_id')
    version_id = data.get('version_id')
    if not project_id or not version_id:
        return jsonify({'success': False, 'message': '项目或版本缺失'}), 400

    case_no = excel_value_to_text(data.get('case_no'))
    if not case_no:
        case_no = str(next_case_number(project_id, version_id))

    title = data.get('title', '')
    requested_status = data.get('status', '未执行')
    case = TestCase(
        project_id=project_id,
        version_id=version_id,
        case_no=case_no,
        module=data.get('module', ''),
        title=title,
        precondition=data.get('precondition', ''),
        steps=data.get('steps', ''),
        expected_result=data.get('expected_result', ''),
        # 新建用例没有填写优先级时使用固定默认值，避免前端编辑下拉框
        # 显示 P0、退出编辑后数据库却仍为空的假象。
        priority=data.get('priority') or 'P0',
        status='' if title_has_strikethrough(title) else requested_status,
        remark=data.get('remark', ''),
        row_height=normalize_row_height(data.get('row_height')),
        sort_order=compute_sort_orders(project_id, version_id, count=1)[0]
    )
    if case.status and case.status not in STATUS_LIST:
        case.status = '未执行'

    custom = data.get('custom_fields', {})
    if not isinstance(custom, dict):
        custom = {}
    valid_keys = {c.key for c in CustomColumn.query.filter_by(
        project_id=project_id, version_id=version_id, is_system=False).all()}
    case.set_custom_fields({k: v for k, v in (custom or {}).items() if k in valid_keys})

    db.session.add(case)
    ensure_case_numbers(project_id, version_id)
    db.session.commit()
    columns = query_version_columns(project_id, version_id)
    return jsonify({'success': True, 'data': case.to_dict([c.to_dict() for c in columns])})


@bp.route('/api/cases/batch', methods=['POST'])
def create_cases_batch():
    data = request.json or {}
    project_id = data.get('project_id')
    version_id = data.get('version_id')
    cases_data = data.get('cases', [])
    if not project_id or not version_id:
        return jsonify({'success': False, 'message': '项目或版本缺失'}), 400
    if not cases_data:
        return jsonify({'success': False, 'message': '没有用例数据'}), 400

    target_id = data.get('insert_target')
    try:
        target_id = int(target_id) if target_id is not None else None
    except (TypeError, ValueError):
        target_id = None
    position = data.get('insert_position')  # 'above' 或 'below'
    insert_column_key = str(data.get('insert_column_key') or '').strip()
    valid_keys = {c.key for c in CustomColumn.query.filter_by(
        project_id=project_id, version_id=version_id, is_system=False).all()}
    # 用例编号列不允许合并。用户从该列发起插入时，必须使用真实目标行，
    # 不能因为同一行的标题/模块等列属于合并区域而自动移动插入点。
    if insert_column_key != 'case_no':
        target_id, position = normalize_merge_insert_target(
            project_id, version_id, target_id, position
        )
    sort_orders = compute_sort_orders(project_id, version_id, target_id, position, len(cases_data))
    next_number = next_case_number(project_id, version_id)

    created = []
    for i, item in enumerate(cases_data):
        item = item if isinstance(item, dict) else {}
        case_no = excel_value_to_text(item.get('case_no'))
        if not case_no:
            case_no = str(next_number)
            next_number += 1
        title = item.get('title', '')
        requested_status = item.get('status', '未执行')
        case = TestCase(
            project_id=project_id,
            version_id=version_id,
            case_no=case_no,
            module=item.get('module', ''),
            title=title,
            precondition=item.get('precondition', ''),
            steps=item.get('steps', ''),
            expected_result=item.get('expected_result', ''),
            # 批量新增（快速添加行）同样保证优先级落库，不依赖前端控件是否存在。
            priority=item.get('priority') or 'P0',
            status='' if title_has_strikethrough(title) else requested_status,
            remark=item.get('remark', ''),
            row_height=normalize_row_height(item.get('row_height')),
            sort_order=sort_orders[i]
        )
        if case.status and case.status not in STATUS_LIST:
            case.status = '未执行'
        custom = item.get('custom_fields', {})
        if not isinstance(custom, dict):
            custom = {}
        case.set_custom_fields({k: v for k, v in (custom or {}).items() if k in valid_keys})
        db.session.add(case)
        created.append(case)

    db.session.flush()
    # 插入完成后立即按列表顺序重排排序值和编号，避免出现 1、2、98、43
    # 或历史空 sort_order 导致的新行位置错乱。
    ordered_cases = normalize_case_order(project_id, version_id, reset_numbers=True)
    inserted_ids = {case.id for case in created}
    if target_id and inserted_ids:
        # 插入点落在合并区域内部时，不能让 rowspan 跨过新增行：
        # 这样会导致浏览器吞掉新增行或后续行的 td，出现整行向前错位。
        # 将原合并区域拆成插入行前后的连续片段，片段不足两行则取消合并，
        # 保证每个用例的真实字段都能独立显示、保存，不丢数据。
        positions = {case.id: index for index, case in enumerate(ordered_cases)}
        for merge in CaseMerge.query.filter_by(
                project_id=project_id, version_id=version_id).all():
            existing_ids = set(merge.get_case_ids())
            existing_positions = [positions[case_id] for case_id in existing_ids
                                  if case_id in positions]
            inserted_positions = [positions[case_id] for case_id in inserted_ids
                                  if case_id in positions]
            if (len(existing_positions) < 2 or not inserted_positions
                    or min(inserted_positions) <= min(existing_positions)
                    or max(inserted_positions) >= max(existing_positions)):
                continue
            start = min(existing_positions)
            end = max(existing_positions)
            fragments = []
            fragment = []
            for case in ordered_cases[start:end + 1]:
                if case.id in existing_ids:
                    fragment.append(case.id)
                elif fragment:
                    fragments.append(fragment)
                    fragment = []
            if fragment:
                fragments.append(fragment)
            valid_fragments = [fragment for fragment in fragments if len(fragment) >= 2]
            if valid_fragments:
                merge.set_case_ids(valid_fragments[0])
                for fragment in valid_fragments[1:]:
                    db.session.add(CaseMerge(
                        project_id=project_id,
                        version_id=version_id,
                        column_key=merge.column_key,
                        case_ids=json.dumps(fragment, ensure_ascii=False),
                    ))
            else:
                db.session.delete(merge)
    db.session.commit()
    columns = query_version_columns(project_id, version_id)
    columns_dict = [c.to_dict() for c in columns]
    return jsonify({'success': True, 'data': [c.to_dict(columns_dict) for c in created]})


@bp.route('/api/cases/<int:case_id>', methods=['PUT'])
def update_case(case_id):
    case = TestCase.query.get_or_404(case_id)
    data = request.json or {}
    was_title_struck = title_has_strikethrough(case.title)
    if 'case_no' in data:
        case_no = excel_value_to_text(data.get('case_no'))
        case.case_no = case_no or str(next_case_number(case.project_id, case.version_id))
    case.module = data.get('module', case.module)
    case.title = data.get('title', case.title)
    case.precondition = data.get('precondition', case.precondition)
    case.steps = data.get('steps', case.steps)
    case.expected_result = data.get('expected_result', case.expected_result)
    case.priority = data.get('priority', case.priority)
    if title_has_strikethrough(case.title):
        # 标题删除线代表该用例暂时不参与执行，直接移除执行结果；
        # 列表、筛选、总结和导出都会按空状态处理。
        clear_title_group_status(case)
    elif 'status' in data and data['status'] in STATUS_LIST:
        case.status = data['status']
    elif was_title_struck:
        # 取消删除线后没有同步提交执行结果时，恢复为可执行的未执行状态。
        case.status = '未执行'
    case.remark = data.get('remark', case.remark)
    if 'row_height' in data:
        case.row_height = normalize_row_height(data.get('row_height'))

    custom = data.get('custom_fields', {}) or {}
    if not isinstance(custom, dict):
        custom = {}
    with db.session.no_autoflush:
        valid_keys = {c.key for c in CustomColumn.query.filter_by(
            project_id=case.project_id, version_id=case.version_id, is_system=False).all()}
    merged = case.get_custom_fields()
    merged.update({k: v for k, v in custom.items() if k in valid_keys})
    case.set_custom_fields(merged)

    db.session.commit()
    columns = query_version_columns(case.project_id, case.version_id)
    return jsonify({'success': True, 'data': case.to_dict([c.to_dict() for c in columns])})


@bp.route('/api/cases/<int:case_id>', methods=['DELETE'])
def delete_case(case_id):
    case = TestCase.query.get_or_404(case_id)
    for merge in CaseMerge.query.filter_by(project_id=case.project_id, version_id=case.version_id).all():
        remaining_ids = [value for value in merge.get_case_ids() if value != case.id]
        if len(remaining_ids) < 2:
            db.session.delete(merge)
        else:
            merge.set_case_ids(remaining_ids)
    db.session.delete(case)
    db.session.flush()
    normalize_case_order(case.project_id, case.version_id, reset_numbers=True)
    db.session.commit()
    return jsonify({'success': True})


@bp.route('/api/cases/batch-delete', methods=['POST'])
def delete_cases_batch():
    data = request.json or {}
    raw_ids = data.get('case_ids') or []
    if not isinstance(raw_ids, list):
        return jsonify({'success': False, 'message': '用例编号格式错误'}), 400
    try:
        case_ids = list(dict.fromkeys(int(case_id) for case_id in raw_ids))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '用例编号格式错误'}), 400
    cases = TestCase.query.filter(TestCase.id.in_(case_ids)).all() if case_ids else []
    for case in cases:
        for merge in CaseMerge.query.filter_by(project_id=case.project_id, version_id=case.version_id).all():
            remaining_ids = [value for value in merge.get_case_ids() if value != case.id]
            if len(remaining_ids) < 2:
                db.session.delete(merge)
            else:
                merge.set_case_ids(remaining_ids)
        db.session.delete(case)
    db.session.flush()
    for project_id, version_id in {
        (case.project_id, case.version_id) for case in cases
    }:
        normalize_case_order(project_id, version_id, reset_numbers=True)
    db.session.commit()
    return jsonify({'success': True, 'data': {'deleted': len(cases)}})


def _merge_runs_for_case_order(member_ids, ordered_ids):
    """按新的用例顺序拆分合并范围，避免移动部分行后扩大合并区域。"""
    member_set = set(member_ids)
    runs = []
    current = []
    for case_id in ordered_ids:
        if case_id in member_set:
            current.append(case_id)
        elif current:
            if len(current) >= 2:
                runs.append(current)
            current = []
    if len(current) >= 2:
        runs.append(current)
    return runs


def _rebuild_merges_for_case_order(project_id, version_id, ordered_cases):
    """根据最终行顺序重建受剪切/复制影响的连续合并关系。"""
    ordered_ids = [case.id for case in ordered_cases]
    merges = CaseMerge.query.filter_by(
        project_id=project_id, version_id=version_id
    ).all()
    for merge in merges:
        runs = _merge_runs_for_case_order(merge.get_case_ids(), ordered_ids)
        if not runs:
            db.session.delete(merge)
            continue
        merge.set_case_ids(runs[0])
        for run in runs[1:]:
            db.session.add(CaseMerge(
                project_id=project_id,
                version_id=version_id,
                column_key=merge.column_key,
                case_ids=json.dumps(run, ensure_ascii=False),
            ))


def _prepare_clipboard_custom_columns(
        source_project_id, source_version_id, target_project_id, target_version_id):
    """为跨版本复制建立自定义列映射，不覆盖目标版本已有列配置。

    同名列优先复用目标列；没有对应列时才在目标版本末尾创建一列。
    这样 1.2.0 和 1.2.1 的列设置可以不同，但复制的自定义字段不会悄悄丢失。
    """
    source_columns = query_version_columns(source_project_id, source_version_id)
    target_columns = query_version_columns(target_project_id, target_version_id)
    target_by_key = {column.key: column for column in target_columns}
    target_by_name = {column.name: column for column in target_columns}
    target_keys = set(target_by_key)
    max_order = max(
        (column.sort_order if column.sort_order is not None else 0
         for column in target_columns),
        default=-1,
    )
    key_map = {}

    for source_column in source_columns:
        if source_column.is_system:
            continue
        target_column = target_by_key.get(source_column.key)
        if target_column is None:
            target_column = target_by_name.get(source_column.name)
        if target_column is None:
            target_key = source_column.key
            if target_key in target_keys:
                suffix = 2
                while f'{target_key}_{suffix}' in target_keys:
                    suffix += 1
                target_key = f'{target_key}_{suffix}'
            max_order += 1
            target_column = CustomColumn(
                project_id=target_project_id,
                version_id=target_version_id,
                name=source_column.name,
                key=target_key,
                is_system=False,
                is_visible=source_column.is_visible,
                width=source_column.width,
                sort_order=max_order,
                text_align=source_column.text_align or 'left',
                aggregate_type=source_column.aggregate_type or '',
                priority_mode=source_column.priority_mode or 'codes',
            )
            db.session.add(target_column)
            db.session.flush()
            target_by_key[target_key] = target_column
            target_by_name[source_column.name] = target_column
            target_keys.add(target_key)
        if not target_column.is_system:
            key_map[source_column.key] = target_column.key

    return key_map, {
        column.key for column in target_by_key.values() if not column.is_system
    }


def _map_clipboard_custom_fields(source_case, custom_key_map, target_custom_keys):
    """按目标版本的自定义列保存字段，避免直接复制旧版本 JSON。"""
    mapped = {}
    for source_key, value in source_case.get_custom_fields().items():
        target_key = custom_key_map.get(source_key)
        if target_key is None and source_key in target_custom_keys:
            target_key = source_key
        if target_key:
            mapped[target_key] = value
    return mapped


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/cases/clipboard', methods=['POST'])
def clipboard_cases(project_id, version_id):
    """复制或剪切用例；复制支持不同项目/版本，剪切仍只允许当前版本。"""
    data = request.json or {}
    action = str(data.get('action') or '').strip().lower()
    if action not in {'copy', 'cut'}:
        return jsonify({'success': False, 'message': '用例操作类型无效'}), 400

    raw_ids = data.get('case_ids') or []
    if not isinstance(raw_ids, list):
        return jsonify({'success': False, 'message': '用例编号格式错误'}), 400
    try:
        case_ids = list(dict.fromkeys(int(case_id) for case_id in raw_ids))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '用例编号格式错误'}), 400
    if not case_ids:
        return jsonify({'success': False, 'message': '请先选择要操作的用例'}), 400

    try:
        source_project_id = int(data.get('source_project_id') or project_id)
        source_version_id = int(data.get('source_version_id') or version_id)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '来源项目或版本无效'}), 400

    source_project = Project.query.filter_by(
        id=source_project_id, data_scope=current_data_scope()
    ).first()
    source_version = Version.query.filter_by(
        id=source_version_id, project_id=source_project_id
    ).first() if source_project else None
    target_project = Project.query.filter_by(
        id=project_id, data_scope=current_data_scope()
    ).first()
    target_version = Version.query.filter_by(
        id=version_id, project_id=project_id
    ).first() if target_project else None
    if not source_version or not target_version:
        return jsonify({'success': False, 'message': '来源或目标版本不存在'}), 404
    if action == 'cut' and (
            source_project_id != project_id or source_version_id != version_id):
        return jsonify({'success': False, 'message': '剪切只支持当前版本，跨版本请使用复制'}), 400

    raw_target_id = data.get('target_case_id')
    try:
        target_id = int(raw_target_id) if raw_target_id not in (None, '', 0, '0') else None
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '粘贴目标行无效'}), 400

    # 直接调用接口时保证目标版本有系统列；来源版本只读，不能因为复制动作
    # 改写来源版本的列配置或其他数据。
    init_system_columns(project_id, version_id)

    target = TestCase.query.filter_by(
        id=target_id, project_id=project_id, version_id=version_id
    ).first() if target_id else None
    if target_id and not target:
        return jsonify({'success': False, 'message': '粘贴目标行不存在或不属于当前版本'}), 404

    source_cases = TestCase.query.filter_by(
        project_id=source_project_id, version_id=source_version_id
    ).all()
    source_cases.sort(key=_case_display_sort_key)
    source_by_id = {case.id: case for case in source_cases}
    if any(case_id not in source_by_id for case_id in case_ids):
        return jsonify({'success': False, 'message': '只能操作来源版本中的用例'}), 400

    target_cases = TestCase.query.filter_by(
        project_id=project_id, version_id=version_id
    ).all()
    target_cases.sort(key=_case_display_sort_key)
    if target_id and target_id in case_ids:
        return jsonify({'success': False, 'message': '粘贴目标行不能是选中的用例'}), 400

    requested_ids = set(case_ids)
    selected_cases = [
        case for case in source_cases if case.id in requested_ids
    ]
    selected_set = {case.id for case in selected_cases}
    source_merges = CaseMerge.query.filter_by(
        project_id=source_project_id, version_id=source_version_id
    ).all()

    custom_key_map, target_custom_keys = _prepare_clipboard_custom_columns(
        source_project_id, source_version_id, project_id, version_id
    )

    # 剪切直接复用原对象；复制则连同自定义字段、行高、执行结果和图片创建新对象。
    pasted_cases = list(selected_cases)
    copied_merge_specs = []
    if action == 'copy':
        case_id_map = {}
        image_replacements = []
        pasted_cases = []
        for source_case in selected_cases:
            copied_case = TestCase(
                project_id=project_id,
                version_id=version_id,
                case_no=source_case.case_no,
                module=source_case.module,
                title=source_case.title,
                precondition=source_case.precondition,
                steps=source_case.steps,
                expected_result=source_case.expected_result,
                priority=source_case.priority,
                status=source_case.status,
                remark=source_case.remark,
                row_height=source_case.row_height or 36,
                sort_order=0,
            )
            copied_case.set_custom_fields(_map_clipboard_custom_fields(
                source_case, custom_key_map, target_custom_keys
            ))
            db.session.add(copied_case)
            db.session.flush()
            case_id_map[source_case.id] = copied_case.id
            pasted_cases.append(copied_case)
            for source_image in source_case.images:
                copied_image = CaseImage(
                    test_case_id=copied_case.id,
                    filename=source_image.filename,
                    file_path=source_image.file_path or '',
                    image_data=bytes(source_image.image_data) if source_image.image_data else None,
                    mime_type=source_image.mime_type,
                )
                db.session.add(copied_image)
                image_replacements.append((copied_case, source_image.id, copied_image))

        db.session.flush()
        image_tag_pattern = re.compile(r'<img\b[^>]*>', re.IGNORECASE)
        for copied_case, source_image_id, copied_image in image_replacements:
            new_src = f'/api/images/{copied_image.id}/content'

            def replace_image_tag(match, old_id=source_image_id,
                                   new_id=copied_image.id, src=new_src):
                tag = match.group(0)
                if not re.search(
                        r'data-image-id\s*=\s*["\']' + str(old_id) + r'["\']',
                        tag, re.IGNORECASE):
                    return tag
                tag = re.sub(
                    r'(data-image-id\s*=\s*["\'])\d+(["\'])',
                    lambda item: item.group(1) + str(new_id) + item.group(2),
                    tag, flags=re.IGNORECASE,
                )
                return re.sub(
                    r'(src\s*=\s*["\'])[^"\']*(["\'])',
                    lambda item: item.group(1) + src + item.group(2),
                    tag, flags=re.IGNORECASE,
                )

            for field in ('module', 'title', 'precondition', 'steps',
                          'expected_result', 'remark'):
                value = getattr(copied_case, field) or ''
                setattr(copied_case, field, image_tag_pattern.sub(replace_image_tag, value))
            custom = copied_case.get_custom_fields()
            for key, value in custom.items():
                if isinstance(value, str):
                    custom[key] = image_tag_pattern.sub(replace_image_tag, value)
            copied_case.set_custom_fields(custom)

        # 只有完整选中一个来源合并组时才复制该合并关系，部分选中不强行合并。
        for source_merge in source_merges:
            member_ids = source_merge.get_case_ids()
            if source_merge.column_key == 'case_no' or len(member_ids) < 2:
                continue
            if set(member_ids).issubset(selected_set):
                copied_merge_specs.append((
                    source_merge.column_key,
                    [case_id_map[case_id] for case_id in member_ids],
                ))

    remaining_cases = (
        [case for case in target_cases if case.id not in selected_set]
        if action == 'cut' else list(target_cases)
    )
    if target_id is None:
        target_index = len(remaining_cases)
    else:
        target_index = next(
            (index for index, case in enumerate(remaining_cases) if case.id == target_id),
            None,
        )
        if target_index is None:
            return jsonify({'success': False, 'message': '无法确定粘贴目标位置'}), 400
    final_cases = (
        remaining_cases[:target_index] + pasted_cases + remaining_cases[target_index:]
    )

    db.session.flush()
    for index, case in enumerate(final_cases, start=1):
        case.sort_order = index * 1000
    for column_key, copied_ids in copied_merge_specs:
        db.session.add(CaseMerge(
            project_id=project_id,
            version_id=version_id,
            column_key=column_key,
            case_ids=json.dumps(copied_ids, ensure_ascii=False),
        ))
    db.session.flush()
    _rebuild_merges_for_case_order(project_id, version_id, final_cases)
    normalize_case_order(project_id, version_id, reset_numbers=True)
    db.session.commit()

    return jsonify({
        'success': True,
        'data': {
            'action': action,
            'count': len(pasted_cases),
            'target_case_id': target_id,
            'case_ids': [case.id for case in pasted_cases],
            'source_project_id': source_project_id,
            'source_version_id': source_version_id,
        },
    })


# ------------------- 统计 -------------------
MEASUREMENT_UNITS = {
    'km': {'family': 'distance', 'factor': Decimal('1000'), 'display': 'km'},
    'm': {'family': 'distance', 'factor': Decimal('1'), 'display': 'm'},
    'mile': {'family': 'distance', 'factor': Decimal('1609.344'), 'display': 'mi'},
    'h': {'family': 'time', 'factor': Decimal('3600'), 'display': 'h'},
    'min': {'family': 'time', 'factor': Decimal('60'), 'display': 'min'},
    's': {'family': 'time', 'factor': Decimal('1'), 'display': 's'},
}


def normalize_measurement_unit(value):
    text_value = str(value or '').strip().lower()
    aliases = {
        '公里': 'km', '千米': 'km', '千米数': 'km', 'km': 'km',
        '米': 'm', 'm': 'm',
        '英里': 'mile', 'mile': 'mile', 'mi': 'mile',
        '小时': 'h', '时': 'h', 'h': 'h',
        '分钟': 'min', '分': 'min', 'min': 'min',
        '秒': 's', 's': 's',
    }
    return aliases.get(text_value)


def parse_measurement(value):
    """解析单元格中的数字和可选单位，支持 1.2、1.2km、1.2 公里。"""
    raw = re.sub(r'<[^>]+>', '', str(value or '')).strip().replace(',', '')
    if not raw:
        return Decimal('0'), None
    matched = re.match(r'^([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*([^\d\s]*)$', raw)
    if not matched:
        return Decimal('0'), None
    try:
        number = Decimal(matched.group(1))
    except (InvalidOperation, ValueError):
        return Decimal('0'), None
    return number, normalize_measurement_unit(matched.group(2))


def infer_column_unit(column_name, values):
    """优先使用单元格显式单位，否则根据列名推断常用单位。"""
    for value in values:
        _, unit = parse_measurement(value)
        if unit:
            return unit
    name = str(column_name or '').lower()
    if re.search(r'公里|千米|\bkm\b', name):
        return 'km'
    if re.search(r'英里|\bmile\b|\bmi\b', name):
        return 'mile'
    if '里程' in name or '路程' in name or '距离' in name:
        return 'km'
    if re.search(r'小时|时长|\bh\b', name):
        return 'h'
    if re.search(r'分钟|\bmin\b', name):
        return 'min'
    if re.search(r'秒|\bs\b', name):
        return 's'
    if re.search(r'米|\bm\b', name):
        return 'm'
    return None


def decimal_sum_text(value):
    """以不带科学计数法、去掉无意义尾零的形式返回总和。"""
    if value == 0:
        return '0'
    text_value = format(value, 'f')
    if '.' in text_value:
        text_value = text_value.rstrip('0').rstrip('.')
    return text_value or '0'


def build_numeric_column_totals(project_id, version_id, columns=None, cases=None):
    columns = columns if columns is not None else query_version_columns(project_id, version_id)
    cases = cases if cases is not None else TestCase.query.filter_by(
        project_id=project_id, version_id=version_id
    ).all()
    totals = []
    for column in columns:
        if (column.aggregate_type or '') != 'sum':
            continue
        values = [export_column_value(case, column) for case in cases]
        target_unit = infer_column_unit(column.name, values)
        total = Decimal('0')
        for value in values:
            number, source_unit = parse_measurement(value)
            if target_unit:
                target = MEASUREMENT_UNITS[target_unit]
                if source_unit:
                    source = MEASUREMENT_UNITS[source_unit]
                    if source['family'] != target['family']:
                        continue
                    total += number * source['factor'] / target['factor']
                else:
                    total += number
            else:
                total += number
        totals.append({
            'key': column.key,
            'name': column.name,
            'value': decimal_sum_text(total),
            'unit': MEASUREMENT_UNITS[target_unit]['display'] if target_unit else '',
        })
    return totals


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/stats', methods=['GET'])
def get_stats(project_id, version_id):
    Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    init_system_columns(project_id, version_id)
    columns = query_version_columns(project_id, version_id)
    all_cases = TestCase.query.filter_by(project_id=project_id, version_id=version_id).all()
    logical_cases = [group[0] for group in logical_case_groups(
        project_id, version_id, all_cases
    ) if group]
    total = len(logical_cases)
    stats = {}
    for status in STATUS_LIST:
        # 与用例列表筛选及页面展示保持一致：历史数据中的空值也属于“未执行”。
        count = sum(1 for case in logical_cases if normalize_status(case_status_value(case)) == status)
        stats[status] = {
            'count': count,
            'percent': round(count / total * 100, 1) if total else 0
        }
    return jsonify({
        'success': True,
        'data': {
            'total': total,
            'stats': stats,
            'numeric_totals': build_numeric_column_totals(
                project_id, version_id, columns=columns, cases=all_cases
            ),
        }
    })


def summary_text(value):
    """把富文本字段转换为总结用纯文本，图片始终不混入问题文字。"""
    value = str(value or '')
    value = re.sub(r'<img\b[^>]*>', '', value, flags=re.IGNORECASE)
    value = re.sub(r'<br\s*/?>', '\n', value, flags=re.IGNORECASE)
    value = re.sub(r'</(?:div|p)>', '\n', value, flags=re.IGNORECASE)
    value = re.sub(r'<[^>]+>', '', value)
    value = html.unescape(value)
    value = re.sub(r'[ \t]+\n', '\n', value)
    return value.strip()


def title_has_strikethrough(value):
    """判断标题的全部可见内容是否都带删除线。

    编辑器可能保存为 ``<s>``/``<strike>``/``<del>``，也可能保存为
    ``style="text-decoration: line-through"``。只有所有非空文本都处于
    删除线节点或删除线样式继承范围内，才移除执行结果；标题只划掉一部分
    时返回 False，避免误清除原有状态。
    """
    raw = str(value or '')
    if not raw.strip():
        return False

    class _StrikeCoverageParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.strike_depth = 0
            self.has_content = False
            self.has_struck_content = False
            self.has_unstruck_content = False
            self.tag_stack = []

        @staticmethod
        def is_strike_tag(tag, attrs):
            if tag.lower() in {'s', 'strike', 'del'}:
                return True
            style = next((value or '' for name, value in attrs if name.lower() == 'style'), '')
            return bool(re.search(
                r'text-decoration(?:-line)?\s*:\s*[^;]*line-through',
                style,
                flags=re.IGNORECASE,
            ))

        def handle_starttag(self, tag, attrs):
            tag_name = tag.lower()
            is_strike = self.is_strike_tag(tag_name, attrs)
            self.tag_stack.append((tag_name, is_strike))
            if is_strike:
                self.strike_depth += 1

        def handle_startendtag(self, tag, attrs):
            # 标题一般不含图片；若含图片，也只有在删除线范围内才算覆盖。
            if tag.lower() == 'img':
                self.has_content = True
                if self.strike_depth == 0:
                    self.has_unstruck_content = True
                else:
                    self.has_struck_content = True

        def handle_endtag(self, tag):
            tag_name = tag.lower()
            for index in range(len(self.tag_stack) - 1, -1, -1):
                if self.tag_stack[index][0] != tag_name:
                    continue
                removed = self.tag_stack[index:]
                del self.tag_stack[index:]
                self.strike_depth = max(
                    0,
                    self.strike_depth - sum(1 for _, is_strike in removed if is_strike),
                )
                break

        def handle_data(self, data):
            if not data.replace('\xa0', ' ').strip():
                return
            self.has_content = True
            if self.strike_depth == 0:
                self.has_unstruck_content = True
            else:
                self.has_struck_content = True

    parser = _StrikeCoverageParser()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:
        # 解析不确定时不清除状态，优先保护历史执行结果。
        return False
    return parser.has_content and parser.has_struck_content and not parser.has_unstruck_content


def status_for_case_title(title, status):
    """标题带删除线时，执行结果按空状态处理。"""
    return '' if title_has_strikethrough(title) else (status or '')


def case_status_value(case):
    """读取用例的有效执行结果，不让删除线标题继续带出旧状态。"""
    return status_for_case_title(case.title, case.status)


def clear_title_group_status(case):
    """标题跨行合并时，删除线作用于整条逻辑用例的执行结果。"""
    related_ids = {case.id}
    for merge in CaseMerge.query.filter_by(
        project_id=case.project_id,
        version_id=case.version_id,
        column_key='title',
    ).all():
        member_ids = set(merge.get_case_ids())
        if case.id in member_ids:
            related_ids.update(member_ids)
    if len(related_ids) == 1:
        case.status = ''
        return
    for member in TestCase.query.filter(
        TestCase.project_id == case.project_id,
        TestCase.version_id == case.version_id,
        TestCase.id.in_(related_ids),
    ).all():
        member.status = ''


def summary_group_is_excluded(group):
    """标题列任一合并成员有删除线时，整条逻辑用例不参与总结。"""
    return any(title_has_strikethrough(member.title) for member in group)


def summary_column_value(case, column):
    if column.is_system:
        return getattr(case, column.key, '')
    return (case.get_custom_fields() or {}).get(column.key, '')


def build_summary_data(project_id, version_id, field_key='remark'):
    """按当前版本生成总结数据，字段和图片均严格限制在当前版本。"""
    version = Version.query.filter_by(id=version_id, project_id=project_id).first()
    if not version:
        return None
    init_system_columns(project_id, version_id)
    columns = query_version_columns(project_id, version_id)
    column_map = {column.key: column for column in columns}
    selected_column = column_map.get(str(field_key or '').strip()) or column_map.get('remark')
    if selected_column is None and columns:
        selected_column = columns[0]

    all_cases = TestCase.query.filter_by(project_id=project_id, version_id=version_id).all()
    logical_groups = [group for group in logical_case_groups(
        project_id, version_id, all_cases
    ) if group]
    excluded_groups = [group for group in logical_groups if summary_group_is_excluded(group)]
    logical_groups = [group for group in logical_groups if not summary_group_is_excluded(group)]
    logical_cases = [group[0] for group in logical_groups]
    total = len(logical_cases)
    counts = {status: sum(1 for case in logical_cases if normalize_status(case.status) == status)
              for status in STATUS_LIST}

    def reasons(groups):
        result = []
        for group in groups:
            case = group[0]
            values = []
            if selected_column:
                for member in group:
                    value = summary_text(summary_column_value(member, selected_column))
                    if value:
                        values.append(value)
            images = []
            for member in group:
                for image in member.images:
                    if image.image_data:
                        images.append(image.to_dict())
            result.append({
                'id': case.id,
                'case_no': case.case_no,
                'title': summary_text(case.title) or '未命名用例',
                'reason': '\n'.join(values) or '未填写问题描述',
                'images': images,
            })
        return result

    completed = total - counts['未执行']
    completed_percent = round(completed / total * 100, 1) if total else 0
    fields = [
        {'key': column.key, 'name': column.name, 'is_system': bool(column.is_system)}
        for column in columns
    ]
    custom_sections = [
        section.to_dict()
        for section in SummarySection.query.filter_by(
            project_id=project_id, version_id=version_id
        ).order_by(SummarySection.sort_order.asc(), SummarySection.id.asc()).all()
    ]
    return {
        'total': total,
        'excluded_strikethrough': len(excluded_groups),
        'completed': completed,
        'completed_percent': completed_percent,
        # 保留旧字段，避免已有页面或外部调用出现兼容问题。
        'executed': completed,
        'success': counts['通过'],
        'fail': counts['失败'],
        'block': counts['阻塞'],
        'skip': counts['跳过'],
        'unexecuted': counts['未执行'],
        'summary_field_key': selected_column.key if selected_column else '',
        'summary_field_name': selected_column.name if selected_column else '',
        'summary_fields': fields,
        'custom_sections': custom_sections,
        'fail_reasons': reasons([group for group in logical_groups if group[0].status == '失败']),
        'skip_reasons': reasons([group for group in logical_groups if group[0].status == '跳过']),
        'block_reasons': reasons([group for group in logical_groups if group[0].status == '阻塞']),
        'can_summarize': counts['未执行'] == 0 and total > 0,
    }


def custom_summary_lines(value):
    """把人工总结内容按行整理成问题列表，空行不参与编号。"""
    return [
        line.strip()
        for line in str(value or '').replace('\r\n', '\n').replace('\r', '\n').split('\n')
        if line.strip()
    ]


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/summary', methods=['GET'])
def get_summary(project_id, version_id):
    data = build_summary_data(
        project_id, version_id, request.args.get('field_key', 'remark')
    )
    if data is None:
        return jsonify({'success': False, 'message': '项目或版本不存在'}), 404
    return jsonify({'success': True, 'data': data})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/summary-sections', methods=['POST'])
def create_summary_section(project_id, version_id):
    """为当前版本新增一个人工总结项。"""
    Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    data = request.json or {}
    title = str(data.get('title') or '').strip()
    if not title:
        return jsonify({'success': False, 'message': '总结标题不能为空'}), 400
    max_order = db.session.query(db.func.max(SummarySection.sort_order)).filter_by(
        project_id=project_id, version_id=version_id
    ).scalar()
    section = SummarySection(
        project_id=project_id,
        version_id=version_id,
        title=title[:255],
        content=str(data.get('content') or ''),
        sort_order=(max_order if max_order is not None else -1) + 1,
    )
    db.session.add(section)
    db.session.commit()
    return jsonify({'success': True, 'data': section.to_dict()})


@bp.route('/api/summary-sections/<int:summary_section_id>', methods=['PUT'])
def update_summary_section(summary_section_id):
    section = SummarySection.query.get_or_404(summary_section_id)
    data = request.json or {}
    if 'title' in data:
        title = str(data.get('title') or '').strip()
        if not title:
            return jsonify({'success': False, 'message': '总结标题不能为空'}), 400
        section.title = title[:255]
    if 'content' in data:
        section.content = str(data.get('content') or '')
    if 'sort_order' in data:
        try:
            section.sort_order = max(0, int(data.get('sort_order')))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': '总结排序值无效'}), 400
    db.session.commit()
    return jsonify({'success': True, 'data': section.to_dict()})


@bp.route('/api/summary-sections/<int:summary_section_id>', methods=['DELETE'])
def delete_summary_section(summary_section_id):
    section = SummarySection.query.get_or_404(summary_section_id)
    db.session.delete(section)
    db.session.commit()
    return jsonify({'success': True})


@bp.route('/api/summary-sections/<int:summary_section_id>/images', methods=['POST'])
def upload_summary_section_images(summary_section_id):
    """保存自定义总结中粘贴的图片。"""
    section = SummarySection.query.get_or_404(summary_section_id)
    files = request.files.getlist('images') or request.files.getlist('file')
    if not files:
        return jsonify({'success': False, 'message': '未上传图片'}), 400
    created = []
    for file in files:
        image_data = file.read()
        mime_type = detect_image_mime(image_data, file.mimetype, file.filename)
        if not image_data or not mime_type.startswith('image/'):
            continue
        image = SummarySectionImage(
            summary_section_id=section.id,
            filename=secure_filename(file.filename or '总结图片') or '总结图片',
            image_data=image_data,
            mime_type=mime_type,
        )
        db.session.add(image)
        created.append(image)
    if not created:
        return jsonify({'success': False, 'message': '未找到有效图片'}), 400
    db.session.commit()
    return jsonify({'success': True, 'data': [image.to_dict() for image in created]})


@bp.route('/api/summary-images/<int:summary_image_id>/content', methods=['GET'])
def get_summary_image_content(summary_image_id):
    image = SummarySectionImage.query.get_or_404(summary_image_id)
    return send_file(
        io.BytesIO(bytes(image.image_data)),
        mimetype=detect_image_mime(image.image_data, image.mime_type, image.filename),
    )


@bp.route('/api/summary-images/<int:summary_image_id>', methods=['DELETE'])
def delete_summary_image(summary_image_id):
    image = SummarySectionImage.query.get_or_404(summary_image_id)
    db.session.delete(image)
    db.session.commit()
    return jsonify({'success': True})


def summary_section_content_html(section):
    """将自定义总结正文转换为安全 HTML，并把图片内嵌到导出结果。"""
    raw = str(section.get('content') or '')
    image_map = {
        int(image.get('id')): image
        for image in section.get('images', [])
        if str(image.get('id') or '').isdigit()
    }

    def replace_image(match):
        image_id_match = re.search(
            r'data-summary-image-id\s*=\s*["\'](\d+)["\']',
            match.group(0), flags=re.IGNORECASE
        )
        if not image_id_match:
            return ''
        image_info = image_map.get(int(image_id_match.group(1)))
        if not image_info:
            return ''
        image = db.session.get(SummarySectionImage, int(image_info['id']))
        if not image or not image.image_data:
            return ''
        mime = html.escape(
            detect_image_mime(image.image_data, image.mime_type, image.filename),
            quote=True,
        )
        encoded = base64.b64encode(bytes(image.image_data)).decode('ascii')
        return f'<img src="data:{mime};base64,{encoded}" alt="图片">'

    raw = re.sub(r'<img\b[^>]*>', replace_image, raw, flags=re.IGNORECASE)
    raw = re.sub(r'<(?:script|style|iframe|object|embed|link)\b[^>]*>.*?</(?:script|style|iframe|object|embed|link)>', '', raw, flags=re.IGNORECASE | re.DOTALL)
    allowed = {'br', 'b', 'strong', 'i', 'em', 'u', 's', 'strike', 'del', 'p', 'div', 'span', 'ul', 'ol', 'li', 'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'img'}

    def keep_tag(match):
        closing = bool(match.group(1))
        name = match.group(2).lower()
        if name not in allowed:
            return ''
        return f'</{name}>' if closing else f'<{name}>'

    return re.sub(r'<\s*(/?)\s*([a-zA-Z][a-zA-Z0-9]*)\b[^>]*>', keep_tag, raw)


def summary_export_html(project, version, data, show_images):
    """生成自包含总结 HTML；图片直接使用数据库二进制转成 data URI。"""
    sections = (
        ('失败问题', data['fail_reasons']),
        ('阻塞问题', data['block_reasons']),
        ('跳过问题', data['skip_reasons']),
    )
    def render_items(items):
        if not items:
            return '<p class="empty">无</p>'
        html_items = []
        for item in items:
            images = ''
            if show_images:
                image_tags = []
                for image in item.get('images', []):
                    record = db.session.get(CaseImage, image['id'])
                    if not record or not record.image_data:
                        continue
                    encoded = base64.b64encode(bytes(record.image_data)).decode('ascii')
                    mime = html.escape(
                        detect_image_mime(record.image_data, record.mime_type, record.filename),
                        quote=True,
                    )
                    image_tags.append(
                        f'<img src="data:{mime};base64,{encoded}" alt="图片">'
                    )
                if image_tags:
                    images = '<div class="summary-images">' + ''.join(image_tags) + '</div>'
            html_items.append(
                f'<li><strong>{html.escape(str(item.get("title") or "未命名用例"))}</strong>'
                f'：<span class="summary-reason">{html.escape(str(item.get("reason") or "未填写问题描述")).replace(chr(10), "<br>")}</span> '
                f'（{html.escape(str(item.get("case_no") or "未编号"))}）{images}</li>'
            )
        return '<ol>' + ''.join(html_items) + '</ol>'

    section_html = ''.join(
        f'<section><h2>{title}（{len(items)}）</h2>{render_items(items)}</section>'
        for title, items in sections
    )
    custom_blocks = []
    for section in data.get('custom_sections', []):
        custom_title = html.escape(str(section.get('title') or '自定义总结'))
        plain_content = re.sub(r'<[^>]*>', ' ', str(section.get('content') or ''))
        lines = custom_summary_lines(plain_content)
        content_html = summary_section_content_html(section) if lines or section.get('images') else ''
        if not content_html:
            content_html = '<p class="empty">无</p>'
        custom_blocks.append(
            f'<section class="custom-summary-section"><h2>{custom_title}（{len(lines)}）</h2>'
            f'{content_html}</section>'
        )
    custom_html = ''.join(custom_blocks)
    image_note = '显示图片' if show_images else '不显示图片'
    excluded_note = (
        f"　|　已排除标题带删除线的 {data.get('excluded_strikethrough', 0)} 条用例"
        if data.get('excluded_strikethrough') else ''
    )
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>{html.escape(project.name)} / {html.escape(version.version_name)} 执行总结</title>
<style>
body{{margin:0;padding:28px;background:#f5f7fa;color:#303133;font:14px/1.7 "Microsoft YaHei",sans-serif}}
.page{{max-width:1100px;margin:auto;background:#fff;padding:28px 34px;border-radius:10px}}
h1{{margin:0 0 4px}} .meta{{color:#909399;margin-bottom:20px}}
.cards{{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin-bottom:26px}}
.card{{padding:12px;text-align:center;background:#f5f7fa;border-radius:8px}} .num{{font-size:25px;font-weight:bold}}
section{{margin-top:22px}} h2{{font-size:17px;border-bottom:1px solid #ebeef5;padding-bottom:7px}}
li{{margin:8px 0;font-size:16px;line-height:1.7}} .summary-reason{{color:#f56c6c}} .empty{{color:#909399;font-size:16px}} .summary-images{{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}}
.custom-summary-content{{white-space:normal;line-height:1.8;padding:10px 14px;background:#f8f9fb;border-radius:6px}}
.summary-images img{{max-width:220px;max-height:160px;object-fit:contain;border:1px solid #dcdfe6;border-radius:5px}}
@media(max-width:760px){{.cards{{grid-template-columns:repeat(3,1fr)}}}}
</style></head><body><main class="page">
<h1>{html.escape(project.name)} / {html.escape(version.version_name)} 执行总结</h1>
<div class="meta">总结字段：{html.escape(data['summary_field_name'] or '备注')}　|　{image_note}{excluded_note}</div>
<div class="cards"><div class="card"><div class="num">{data['total']}</div>总用例</div>
<div class="card"><div class="num">{data['completed']}</div>完成</div><div class="card completion"><div class="num">{data['completed_percent']}%</div>完成率</div><div class="card"><div class="num">{data['unexecuted']}</div>未执行</div>
<div class="card"><div class="num">{data['success']}</div>通过</div><div class="card"><div class="num">{data['fail']}</div>失败</div><div class="card"><div class="num">{data['block']}</div>阻塞</div><div class="card"><div class="num">{data['skip']}</div>跳过</div></div>
{section_html}{custom_html}</main></body></html>'''


def render_summary_png(project, version, data, show_images):
    """使用 Pillow 直接生成 PNG，避免浏览器 SVG/Canvas 污染导致导出失败。"""
    width = 1200
    margin = 60
    content_width = width - margin * 2
    background = (245, 247, 250)
    text_color = (48, 49, 51)
    muted_color = (144, 147, 153)
    red_color = (245, 108, 108)

    font_paths = [
        os.path.join('C:', os.sep, 'Windows', 'Fonts', 'msyh.ttc'),
        os.path.join('C:', os.sep, 'Windows', 'Fonts', 'NotoSansSC-VF.ttf'),
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    ]

    def font(size, bold=False):
        candidates = font_paths[:]
        if bold:
            candidates.insert(0, os.path.join('C:', os.sep, 'Windows', 'Fonts', 'msyhbd.ttc'))
        for path in candidates:
            try:
                return PILImageFont.truetype(path, size, index=0)
            except (OSError, TypeError):
                continue
        return PILImageFont.load_default()

    title_font = font(28, True)
    meta_font = font(15)
    section_font = font(20, True)
    body_font = font(16)
    bold_font = font(16, True)
    small_font = font(14)
    card_num_font = font(25, True)

    # 先使用足够高度的画布，内容绘制完成后再裁剪，避免长总结在 1000px 处被截断。
    image = PILImage.new('RGB', (width, 6000), background)
    draw = PILImageDraw.Draw(image)

    def wrap_text(value, text_font, max_width):
        text = str(value or '')
        lines = []
        for paragraph in text.replace('\r\n', '\n').split('\n'):
            if not paragraph:
                lines.append('')
                continue
            current = ''
            for char in paragraph:
                candidate = current + char
                if current and draw.textlength(candidate, font=text_font) > max_width:
                    lines.append(current)
                    current = char
                else:
                    current = candidate
            lines.append(current)
        return lines or ['']

    def draw_lines(value, x, y, text_font, color, max_width, line_height=26):
        lines = wrap_text(value, text_font, max_width)
        for line in lines:
            draw.text((x, y), line, font=text_font, fill=color)
            y += line_height
        return y

    def rounded_box(x, y, w, h, fill, radius=8):
        draw.rounded_rectangle((x, y, x + w, y + h), radius=radius, fill=fill)

    y = 42
    draw.text((margin, y), f'{project.name} / {version.version_name} 执行总结', font=title_font, fill=text_color)
    y += 48
    field_name = data.get('summary_field_name') or '备注'
    image_note = '显示图片' if show_images else '不显示图片'
    excluded_note = (
        f"  |  已排除标题带删除线的 {data.get('excluded_strikethrough', 0)} 条用例"
        if data.get('excluded_strikethrough') else ''
    )
    draw.text((margin, y), f'总结字段：{field_name}  |  {image_note}{excluded_note}', font=meta_font, fill=muted_color)
    y += 38

    cards = [
        ('总用例', data.get('total', 0), (245, 247, 250), text_color),
        ('完成', data.get('completed', 0), (245, 247, 250), text_color),
        ('完成率', f"{data.get('completed_percent', 0)}%", (238, 246, 255), (64, 158, 255)),
        ('未执行', data.get('unexecuted', 0), (245, 247, 250), text_color),
        ('通过', data.get('success', 0), (240, 249, 235), (103, 194, 58)),
        ('失败', data.get('fail', 0), (254, 240, 240), (245, 108, 108)),
        ('阻塞', data.get('block', 0), (253, 246, 236), (230, 162, 60)),
        ('跳过', data.get('skip', 0), (236, 245, 255), (64, 158, 255)),
    ]
    card_gap = 12
    card_width = (content_width - card_gap * 3) // 4
    card_height = 78
    for index, (label, value, fill, number_color) in enumerate(cards):
        row, column = divmod(index, 4)
        x = margin + column * (card_width + card_gap)
        card_y = y + row * (card_height + card_gap)
        rounded_box(x, card_y, card_width, card_height, fill)
        value_text = str(value)
        value_box = draw.textbbox((0, 0), value_text, font=card_num_font)
        value_x = x + (card_width - (value_box[2] - value_box[0])) // 2
        draw.text((value_x, card_y + 10), value_text, font=card_num_font, fill=number_color)
        label_box = draw.textbbox((0, 0), label, font=small_font)
        label_x = x + (card_width - (label_box[2] - label_box[0])) // 2
        draw.text((label_x, card_y + 49), label, font=small_font, fill=text_color)
    y += 2 * card_height + card_gap + 30

    sections = (
        ('失败问题', data.get('fail_reasons') or []),
        ('阻塞问题', data.get('block_reasons') or []),
        ('跳过问题', data.get('skip_reasons') or []),
    )
    for section_title, items in sections:
        draw.text((margin, y), f'{section_title}（{len(items)}）', font=section_font, fill=text_color)
        y += 36
        draw.line((margin, y, width - margin, y), fill=(235, 238, 245), width=1)
        y += 14
        if not items:
            draw.text((margin + 6, y), '无', font=small_font, fill=muted_color)
            y += 30
            continue
        for item_index, item in enumerate(items, 1):
            title = str(item.get('title') or '未命名用例')
            reason = str(item.get('reason') or '未填写问题描述')
            case_no = str(item.get('case_no') or '未编号')
            prefix = f'{item_index}. {title}：'
            draw.text((margin + 6, y), prefix, font=bold_font, fill=text_color)
            prefix_width = draw.textlength(prefix, font=bold_font)
            reason_x = margin + 6 + int(prefix_width)
            reason_width = max(220, width - margin - reason_x - 90)
            reason_y = draw_lines(reason, reason_x, y, body_font, red_color, reason_width)
            case_text = f'（{case_no}）'
            draw.text((width - margin - draw.textlength(case_text, font=small_font), reason_y - 26), case_text, font=small_font, fill=text_color)
            y = max(reason_y, y + 26) + 8
            if show_images:
                for image_info in item.get('images') or []:
                    record = db.session.get(CaseImage, image_info.get('id'))
                    if not record or not record.image_data:
                        continue
                    try:
                        embedded = PILImage.open(io.BytesIO(bytes(record.image_data))).convert('RGB')
                        embedded.thumbnail((220, 160))
                        image.paste(embedded, (reason_x, y))
                        y += embedded.height + 12
                    except Exception:
                        continue
            y += 8
        y += 12

    for section in data.get('custom_sections', []):
        custom_title = str(section.get('title') or '自定义总结')
        lines = custom_summary_lines(section.get('content'))
        draw.text((margin, y), f'{custom_title}（{len(lines)}）', font=section_font, fill=text_color)
        y += 36
        draw.line((margin, y, width - margin, y), fill=(235, 238, 245), width=1)
        y += 14
        if not lines:
            draw.text((margin + 6, y), '无', font=small_font, fill=muted_color)
            y += 30
            continue
        for item_index, line in enumerate(lines, 1):
            prefix = f'{item_index}. '
            draw.text((margin + 6, y), prefix, font=bold_font, fill=text_color)
            prefix_width = draw.textlength(prefix, font=bold_font)
            y = draw_lines(
                line, margin + 6 + int(prefix_width), y, body_font,
                text_color, content_width - 12 - int(prefix_width)
            )
            y += 8
        y += 24

    # 总结内容可能很多，导出图高度必须随实际绘制内容增长，不能截断长总结。
    final_height = max(900, y + 35)
    if final_height != image.height:
        image = image.crop((0, 0, width, final_height))
    output = io.BytesIO()
    image.save(output, format='PNG', optimize=True)
    return output.getvalue()


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/summary/export', methods=['GET'])
def export_summary(project_id, version_id):
    project = db.session.get(Project, project_id)
    version = Version.query.filter_by(id=version_id, project_id=project_id).first()
    if not project or not version:
        return jsonify({'success': False, 'message': '项目或版本不存在'}), 404
    data = build_summary_data(
        project_id, version_id, request.args.get('field_key', 'remark')
    )
    show_images = request.args.get('show_images', '0').lower() in {'1', 'true', 'yes'}
    file_format = request.args.get('format', 'html').lower()
    if file_format not in {'html', 'png', 'svg'}:
        return jsonify({'success': False, 'message': '导出格式不支持'}), 400
    if file_format == 'html':
        content = summary_export_html(project, version, data, show_images).encode('utf-8')
        return send_file(
            io.BytesIO(content), as_attachment=True,
            download_name=f'{project.name}_{version.version_name}_执行总结.html',
            mimetype='text/html; charset=utf-8'
        )
    if file_format == 'png':
        content = render_summary_png(project, version, data, show_images)
        return send_file(
            io.BytesIO(content), as_attachment=True,
            download_name=f'{project.name}_{version.version_name}_执行总结.png',
            mimetype='image/png'
        )
    html_content = summary_export_html(project, version, data, show_images)
    style_match = re.search(r'<style>([\s\S]*?)</style>', html_content, re.IGNORECASE)
    body_match = re.search(r'<body>([\s\S]*?)</body>', html_content, re.IGNORECASE)
    svg_style = style_match.group(1) if style_match else ''
    svg_body = body_match.group(1) if body_match else ''
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="900" '
        'viewBox="0 0 1200 900"><foreignObject x="0" y="0" width="1200" height="900">'
        '<div xmlns="http://www.w3.org/1999/xhtml" style="width:1120px;min-height:820px;padding:40px;background:#f5f7fa">'
        f'<style>{svg_style}</style>'
        + svg_body
        + '</div></foreignObject></svg>'
    ).encode('utf-8')
    return send_file(
        io.BytesIO(svg), as_attachment=True,
        download_name=f'{project.name}_{version.version_name}_执行总结.svg',
        mimetype='image/svg+xml'
    )


# ------------------- Excel 导入 -------------------
def _xml_local_name(tag):
    return tag.rsplit('}', 1)[-1]


def _xml_attr(element, name):
    for key, value in element.attrib.items():
        if _xml_local_name(key) == name:
            return value
    return None


def _active_worksheet_xml_path(archive):
    """返回工作簿当前活动工作表的 XML 路径。"""
    workbook = ET.fromstring(archive.read('xl/workbook.xml'))
    sheets = [node for node in workbook.iter() if _xml_local_name(node.tag) == 'sheet']
    active_tab = 0
    for node in workbook.iter():
        if _xml_local_name(node.tag) == 'workbookView':
            try:
                active_tab = int(node.attrib.get('activeTab', 0))
            except (TypeError, ValueError):
                active_tab = 0
            break
    sheet = sheets[min(max(active_tab, 0), max(len(sheets) - 1, 0))]
    relation_id = _xml_attr(sheet, 'id')
    rels = ET.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
    target = None
    for relation in rels.iter():
        if relation.attrib.get('Id') == relation_id:
            target = relation.attrib.get('Target')
            break
    if not target:
        raise ValueError('无法定位 Excel 活动工作表')
    if target.startswith('/'):
        return target.lstrip('/')
    return posixpath.normpath(posixpath.join('xl', target))


def inspect_excel_bounds(file_storage):
    """快速扫描工作表 XML，只找真实有值的行和合并范围。

    某些 Excel 文件会把整张表写成带格式的空行/空列，openpyxl 的
    max_row/max_column 会因此膨胀。这里不读取单元格值，只扫描 XML 的
    有值节点，避免后续 iter_rows 遍历几十万空单元格。
    """
    stream = getattr(file_storage, 'stream', file_storage)
    stream.seek(0)
    try:
        with ZipFile(stream) as archive:
            sheet_path = _active_worksheet_xml_path(archive)
            last_value_row = 1
            merge_refs = []
            # 只按 XML 行块扫描，不让 openpyxl/ElementTree 为数万条格式空行
            # 创建对象。带值单元格一定包含 v、is 或 f 节点；只有样式的空行会被跳过。
            worksheet_bytes = archive.read(sheet_path)
            # Excel 软件、WPS 以及部分第三方导出库会给 OOXML 标签加命名空间
            # 前缀，例如 <x:row>、<x:v>、<x:mergeCell>。不能只查找字面量
            # <row>/<mergeCell>，否则会把整张表误判为只有表头，最终出现
            # “导入成功但导入 0 条”的结果。
            xml_prefix = rb'(?:[A-Za-z_][A-Za-z0-9_.-]*:)?'
            row_open_pattern = re.compile(rb'<' + xml_prefix + rb'row\b[^>]*>')
            row_close_pattern = re.compile(rb'</' + xml_prefix + rb'row\s*>')
            value_pattern = re.compile(rb'<' + xml_prefix + rb'(?:v|is|f)\b')
            row_matches = list(row_open_pattern.finditer(worksheet_bytes))
            for row_match in row_matches:
                row_end_match = row_close_pattern.search(worksheet_bytes, row_match.end())
                if not row_end_match:
                    continue
                row_number_match = re.search(rb'\br="(\d+)"', row_match.group(0))
                if not row_number_match:
                    continue
                row_number = int(row_number_match.group(1))
                row_body = worksheet_bytes[row_match.end():row_end_match.start()]
                if value_pattern.search(row_body):
                    last_value_row = max(last_value_row, row_number)

            merge_pattern = re.compile(rb'<' + xml_prefix + rb'mergeCell\b[^>]*>')
            for merge_match in merge_pattern.finditer(worksheet_bytes):
                ref_match = re.search(rb'\bref="([^"]+)"', merge_match.group(0))
                if ref_match:
                    merge_refs.append(ref_match.group(1).decode('utf-8'))

            merge_ranges = []
            for reference in merge_refs:
                try:
                    merge_range = CellRange(reference)
                except ValueError:
                    continue
                merge_ranges.append(merge_range)
                last_value_row = max(last_value_row, merge_range.max_row)
            return last_value_row, merge_ranges
    finally:
        stream.seek(0)


def load_xlsx_images(raw_bytes):
    """读取 xlsx 工作表中的浮动图片，并按其左上角锚点归属到单元格。

    openpyxl 的 ``read_only=True`` 适合大表读取单元格，但不会加载工作表的
    drawing 图片。导入流程仍使用只读工作簿读取文本，同时用一个普通工作簿
    只读取图片锚点和二进制内容，避免把图片误当成空单元格。
    """
    with ZipFile(io.BytesIO(raw_bytes)) as archive:
        has_embedded_images = any(
            name.startswith('xl/media/') for name in archive.namelist()
        )
    if not has_embedded_images:
        return None, {}, 1

    workbook = openpyxl.load_workbook(
        io.BytesIO(raw_bytes), read_only=False, data_only=False
    )
    worksheet = workbook.active
    images_by_cell = {}
    max_image_row = 1
    for image_index, image in enumerate(getattr(worksheet, '_images', []), start=1):
        anchor = getattr(image, 'anchor', None)
        marker = getattr(anchor, '_from', None)
        if marker is None:
            continue
        row_number = int(marker.row) + 1
        column_number = int(marker.col) + 1
        image_data = image._data()
        if not image_data:
            continue
        image_format = str(getattr(image, 'format', '') or 'png').lower()
        if image_format == 'jpg':
            image_format = 'jpeg'
        filename = f'excel_image_{row_number}_{column_number}_{image_index}.{image_format}'
        images_by_cell.setdefault((row_number, column_number), []).append({
            'filename': filename,
            'image_data': bytes(image_data),
            'mime_type': detect_image_mime(image_data, '', filename),
        })
        max_image_row = max(max_image_row, row_number)
    return workbook, images_by_cell, max_image_row


def safe_custom_key(name):
    """生成不会与系统字段冲突的自定义列 key"""
    # 统一使用稳定的 ASCII key，避免表头包含特殊字符、过长或重复时
    # 无法作为前端字段标识的问题。
    normalized = re.sub(r'[^0-9A-Za-z_]+', '_', name).strip('_').lower()
    if not normalized:
        normalized = 'column'
    if normalized[0].isdigit():
        normalized = f'column_{normalized}'
    return f"c_{normalized}"


def excel_value_to_text(value):
    """将 Excel 单元格值转换为适合保存到文本字段的内容。"""
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def normalize_import_header(value):
    """统一 Excel 表头写法，兼容空格、换行、全角符号和 BOM。

    不直接修改用户的表头显示文字，只用于匹配系统字段。例如“测试\n步骤”、
    “测试步骤（必填）”和“test_steps”会被归一化后参与同一套别名匹配。
    """
    text_value = unicodedata.normalize('NFKC', excel_value_to_text(value))
    text_value = text_value.replace('\ufeff', '').replace('\u200b', '')
    # 模板常在系统表头后标注必填/选填，标注不属于字段名称。
    text_value = re.sub(
        r'[（(\[【]\s*(?:必填|选填|可选|required|optional)\s*[）)\]】]',
        '', text_value, flags=re.IGNORECASE,
    )
    text_value = re.sub(r'\s+', '', text_value)
    text_value = re.sub(r'[\\/:：._（）()【】\[\]{}<>《》]', '', text_value)
    return text_value.casefold()


IMPORT_SYSTEM_HEADER_ALIASES = {
    # 用例编号
    '用例编号': 'case_no', '用例序号': 'case_no', '测试用例编号': 'case_no',
    '测试用例序号': 'case_no', '用例id': 'case_no', '测试用例id': 'case_no',
    'testcaseid': 'case_no', '序号': 'case_no', '编号': 'case_no',
    'id': 'case_no', 'no': 'case_no', 'caseno': 'case_no', 'caseid': 'case_no',
    # 模块/标题
    '模块': 'module', '模块名称': 'module', '功能模块': 'module', 'module': 'module',
    '标题': 'title', '用例标题': 'title', '测试标题': 'title', '用例名称': 'title',
    '测试用例': 'title', '测试项': 'title', '测试点': 'title', '功能点': 'title',
    'title': 'title', 'testtitle': 'title',
    # 前置条件/步骤
    '前置条件': 'precondition', '前提条件': 'precondition', '前置': 'precondition',
    'precondition': 'precondition', 'preconditions': 'precondition',
    '步骤': 'steps', '操作步骤': 'steps', '测试步骤': 'steps', '执行步骤': 'steps',
    '操作流程': 'steps', '测试操作': 'steps', '步骤说明': 'steps',
    'steps': 'steps', 'action': 'steps', 'actions': 'steps', 'teststeps': 'steps',
    # 预期结果
    '预期结果': 'expected_result', '期望结果': 'expected_result', '预期': 'expected_result',
    '期望': 'expected_result', '验证结果': 'expected_result',
    'expectedresult': 'expected_result', 'expected': 'expected_result', 'expect': 'expected_result',
    # 优先级/执行结果
    '优先级': 'priority', '优先级别': 'priority', '级别': 'priority', 'priority': 'priority',
    '执行结果': 'status', '测试结果': 'status', '执行状态': 'status', '测试状态': 'status',
    '状态': 'status', 'result': 'status', 'executionresult': 'status', 'status': 'status',
    # 备注
    '备注': 'remark', '测试备注': 'remark', '备注信息': 'remark', '说明': 'remark',
    '补充说明': 'remark', '其他说明': 'remark', 'remark': 'remark', 'note': 'remark',
    'notes': 'remark', 'comment': 'remark', 'comments': 'remark',
}

# Excel/WPS 经常在最左侧增加一个勾选列。只有当整列确实都是勾选符号时才忽略，
# 避免把用户真正名为“选择”的自定义字段误删。
IMPORT_SELECTION_HEADERS = {
    '□', '☐', '☑', '☒', '选择', '选择框', '勾选', '复选框', 'checkbox', 'check',
}
IMPORT_SELECTION_VALUES = {
    '', '□', '☐', '☑', '☒', '■', '√', '✓', '✔', '×', 'x', 'yes', 'no', 'true', 'false',
}


def import_system_key(header):
    """返回表头对应的系统字段；无法匹配时返回 None。"""
    return IMPORT_SYSTEM_HEADER_ALIASES.get(normalize_import_header(header))


def is_selection_value(value):
    """判断单元格是否只是勾选框标记，而不是业务数据。"""
    normalized = unicodedata.normalize('NFKC', excel_value_to_text(value)).casefold()
    return normalized in IMPORT_SELECTION_VALUES


def should_ignore_import_column(header, data_rows, index):
    """判断是否为纯勾选列或完全空列。"""
    header_text = excel_value_to_text(header)
    header_key = normalize_import_header(header_text)
    values = [
        row[index].value if index < len(row) and hasattr(row[index], 'value') else
        (row[index] if index < len(row) else None)
        for row in data_rows
    ]
    if not header_key:
        return all(not excel_value_to_text(value) for value in values)
    if header_key not in {normalize_import_header(item) for item in IMPORT_SELECTION_HEADERS}:
        return False
    meaningful_values = [value for value in values if excel_value_to_text(value)]
    if not meaningful_values:
        return True
    selection_count = sum(is_selection_value(value) for value in meaningful_values)
    # 合并的章节标题行可能在选择列写入标题文本；只要绝大多数实际内容仍是
    # 勾选标记，就按辅助列处理，不让这一行把整列误判成业务字段。
    return selection_count / len(meaningful_values) >= 0.8


def unique_import_header(header, used_headers, column_number):
    """为重复/空表头生成稳定显示名，保证一次导入不会因重复表头直接失败。"""
    text_value = excel_value_to_text(header)
    if not text_value:
        text_value = f'自定义列{column_number}'
    candidate = text_value
    suffix = 2
    while normalize_import_header(candidate) in used_headers:
        candidate = f'{text_value}_{suffix}'
        suffix += 1
    used_headers.add(normalize_import_header(candidate))
    return candidate


def excel_cell_to_text(cell, preserve_strike=True):
    """读取单元格内容，并把 Excel 的删除线样式保存为安全的 HTML 标记。"""
    value = cell.value if hasattr(cell, 'value') else cell
    text_value = excel_value_to_text(value)
    if not text_value or not preserve_strike:
        return text_value
    font = getattr(cell, 'font', None)
    if font is not None and font.strike:
        return f'<s>{html.escape(text_value, quote=False)}</s>'
    return text_value


class LegacyExcelCell:
    """给旧版 .xls 单元格提供 openpyxl 读取代码所需的最小接口。"""

    def __init__(self, value, strike=False):
        self.value = value
        self.font = type('LegacyFont', (), {'strike': strike})()


def load_delimited_text(raw_bytes):
    """读取 CSV/TSV 文本表格，兼容扩展名误写成 .xls 的模板。

    只接受能正常解码且至少包含逗号、制表符、分号或竖线分隔结构的文本，
    避免把任意损坏的二进制文件误当成表格。文本表格没有 Excel 图片/合并信息。
    """
    if not raw_bytes or b'\x00' in raw_bytes[:4096]:
        raise ValueError('文本表格为空或编码无法识别')

    text_value = None
    for encoding in ('utf-8-sig', 'gb18030', 'utf-16', 'utf-16-le', 'utf-16-be'):
        try:
            candidate = raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
        if candidate.strip():
            text_value = candidate
            break
    if text_value is None:
        raise ValueError('文本表格编码无法识别，请另存为 UTF-8 CSV 或标准 Excel 文件')

    sample = text_value[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',\t;|')
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = '\t' if '\t' in sample else ','
    if delimiter not in sample:
        raise ValueError('文件不是可识别的 Excel、CSV 或 TSV 表格')

    parsed_rows = list(csv.reader(io.StringIO(text_value), delimiter=delimiter))
    if not parsed_rows:
        raise ValueError('文本表格为空或缺少表头')
    column_count = max((len(row) for row in parsed_rows), default=0)
    if column_count < 2:
        raise ValueError('文本表格缺少列分隔符，请检查文件格式')

    rows = [
        [LegacyExcelCell(row[index] if index < len(row) else '') for index in range(column_count)]
        for row in parsed_rows
    ]
    last_data_row = max(
        (index + 1 for index, row in enumerate(rows)
         if any(excel_value_to_text(cell.value) for cell in row)),
        default=1,
    )
    return None, rows, last_data_row, []


def load_legacy_xls(raw_bytes):
    """读取旧版二进制 .xls，转换为当前导入流程使用的单元格结构。"""
    try:
        import xlrd
    except ImportError as exc:
        raise ValueError('检测到旧版 .xls 文件，请先执行 pip install -r requirements.txt') from exc

    try:
        book = xlrd.open_workbook(file_contents=raw_bytes, formatting_info=True)
        sheet = book.sheet_by_index(0)
    except Exception as exc:
        raise ValueError('Excel 文件损坏，或文件扩展名与实际格式不一致') from exc

    def cell_at(row_index, col_index):
        cell = sheet.cell(row_index, col_index)
        strike = False
        try:
            xf = book.xf_list[cell.xf_index]
            strike = bool(book.font_list[xf.font_index].struck_out)
        except Exception:
            pass
        return LegacyExcelCell(cell.value, strike)

    rows = [
        [cell_at(row_index, col_index) for col_index in range(sheet.ncols)]
        for row_index in range(sheet.nrows)
    ]
    last_data_row = max(
        (row_index + 1 for row_index, row in enumerate(rows)
         if any(cell.value is not None and str(cell.value).strip() for cell in row)),
        default=1
    )
    merge_ranges = []
    for row_start, row_end, col_start, col_end in sheet.merged_cells:
        merge_ranges.append(CellRange(
            min_col=col_start + 1,
            min_row=row_start + 1,
            max_col=col_end,
            max_row=row_end,
        ))
        last_data_row = max(last_data_row, row_end)
    return book, rows, last_data_row, merge_ranges


def next_case_number(project_id, version_id):
    """返回该版本下下一个可用的数字用例编号。"""
    case_nos = db.session.query(TestCase.case_no).filter_by(
        project_id=project_id, version_id=version_id
    ).all()
    numbers = []
    for (case_no,) in case_nos:
        value = str(case_no or '').strip()
        if value.isdigit():
            numbers.append(int(value))
    return max(numbers, default=0) + 1


STATUS_ALIASES = {
    'pass': '通过', 'passed': '通过', 'success': '通过', '成功': '通过',
    'fail': '失败', 'failed': '失败', 'failure': '失败', '失败': '失败',
    'not run': '未执行', 'notrun': '未执行', 'pending': '未执行', '未执行': '未执行',
    'blocked': '阻塞', 'block': '阻塞', '阻塞': '阻塞',
    'skip': '跳过', 'skipped': '跳过', '跳过': '跳过',
    '通过': '通过',
}


def normalize_status(value):
    """统一 Excel/历史数据中常见的英文和中文执行结果。"""
    text_value = excel_value_to_text(value)
    return STATUS_ALIASES.get(text_value.casefold(), text_value if text_value in STATUS_LIST else '未执行')


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/import', methods=['POST'])
def import_cases(project_id, version_id):
    file = request.files.get('file')
    if not file:
        return jsonify({'success': False, 'message': '未上传文件'}), 400
    import_position = (request.form.get('import_position') or 'bottom').strip().lower()
    if import_position not in {'top', 'bottom'}:
        return jsonify({'success': False, 'message': '导入位置只能选择顶部或底部'}), 400

    wb = None
    image_workbook = None
    imported_images_by_cell = {}
    legacy_book = None
    try:
        version = Version.query.filter_by(id=version_id, project_id=project_id).first()
        if not version:
            return jsonify({'success': False, 'message': '项目或版本不存在'}), 404
        init_system_columns(project_id, version_id)

        # Werkzeug 的部分上传流（尤其是 SpooledTemporaryFile 包装对象）不一定
        # 实现 seekable()，先复制到标准 BytesIO。根据文件头区分 .xlsx 和旧版 .xls。
        raw_bytes = file.read()
        if raw_bytes.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'):
            legacy_book, legacy_rows, last_data_row, worksheet_merges = load_legacy_xls(raw_bytes)
            header_row = [cell.value for cell in legacy_rows[0]] if legacy_rows else ()
            rows = legacy_rows[:last_data_row]
        elif not raw_bytes.startswith(b'PK'):
            # 一些模板虽然扩展名写成 .xls，文件本体实际是 UTF-8 CSV/TSV。
            # 先按文本表格读取，真正的二进制损坏文件仍会给出明确错误。
            legacy_book, legacy_rows, last_data_row, worksheet_merges = load_delimited_text(raw_bytes)
            header_row = [cell.value for cell in legacy_rows[0]] if legacy_rows else ()
            rows = legacy_rows[:last_data_row]
        else:
            excel_stream = io.BytesIO(raw_bytes)
            try:
                last_data_row, worksheet_merges = inspect_excel_bounds(excel_stream)
                wb = openpyxl.load_workbook(excel_stream, read_only=True, data_only=False)
                image_workbook, imported_images_by_cell, image_last_row = load_xlsx_images(raw_bytes)
                last_data_row = max(last_data_row, image_last_row)
            except (BadZipFile, KeyError, ValueError, OSError) as exc:
                raise ValueError(
                    'Excel 文件格式不完整或已损坏，请重新保存为标准 .xlsx 后再导入'
                ) from exc
            ws = wb.active
            header_row = next(
                ws.iter_rows(min_row=1, max_row=1, max_col=ws.max_column, values_only=True),
                ()
            )
            rows = [header_row]
        if not header_row:
            return jsonify({'success': False, 'message': 'Excel 为空或缺少表头'}), 400

        # 第一行是列定义。截掉表头末尾的空单元格，避免 Excel 的格式残留
        # 被误识别为额外列；数据行会在后面保留物理列位置，便于图片和合并范围映射。
        raw_headers = list(header_row)
        last_header_idx = max(
            (idx for idx, value in enumerate(raw_headers) if value is not None and str(value).strip()),
            default=-1
        )
        if last_header_idx < 0:
            return jsonify({'success': False, 'message': 'Excel 第一行缺少表头'}), 400

        # .xlsx/.xls/CSV 在这里统一截掉格式残留列。表头中间的
        # 空列仍保留其物理位置，避免后续读取图片时发生“向前错一列”。
        header_width = last_header_idx + 1
        rows = [list(row[:header_width]) for row in rows]
        if wb is not None and last_data_row >= 2:
            rows.extend(ws.iter_rows(
                min_row=2,
                max_row=last_data_row,
                max_col=header_width,
                values_only=False,
            ))

        headers = [excel_value_to_text(value) for value in raw_headers[:header_width]]
        data_rows_for_header = rows[1:]
        ignored_import_indexes = {
            idx for idx, header in enumerate(headers)
            if should_ignore_import_column(header, data_rows_for_header, idx)
        }

        # 空表头但有数据时自动生成自定义列名，不再因为外部模板多了一列而整张表失败。
        # 纯空列和纯勾选列则忽略；例如本文件最左侧的“□”列就是选择辅助列。
        for idx, header in enumerate(headers):
            if idx in ignored_import_indexes:
                continue
            if not normalize_import_header(header):
                headers[idx] = f'自定义列{idx + 1}'

        # 外部模板经常出现“标题（必填）”“测试\n步骤”或同名列。系统字段按归一化
        # 别名识别；重复列保留为自定义列并自动加后缀，确保数据不因表头重复丢失。
        used_headers = set()
        for idx, header in enumerate(headers):
            if idx in ignored_import_indexes:
                continue
            unique_header = unique_import_header(header, used_headers, idx + 1)
            headers[idx] = unique_header

        # 系统字段按表头自动映射，其余表头自动创建为自定义列。
        mapped_headers = [
            (idx, header, import_system_key(header))
            for idx, header in enumerate(headers)
            if idx not in ignored_import_indexes
        ]
        system_indexes = {mapped for _, _, mapped in mapped_headers if mapped}
        custom_cols = [(idx, header) for idx, header, mapped in mapped_headers if not mapped]

        existing_custom = {c.key: c for c in CustomColumn.query.filter_by(
            project_id=project_id, version_id=version_id, is_system=False).all()}
        existing_custom_by_name = {c.name: c for c in existing_custom.values()}
        max_order = db.session.query(db.func.max(CustomColumn.sort_order)).filter_by(
            project_id=project_id, version_id=version_id).scalar() or 0
        imported_keys = []
        imported_custom_keys = {}
        for idx, h in custom_cols:
            existing_named = existing_custom_by_name.get(h)
            key = existing_named.key if existing_named else safe_custom_key(h)
            # 兼容历史数据中已经存在的同名列，同时避免不同表头转换成同一个 key。
            original_key = key
            suffix = 2
            while key in existing_custom and existing_custom[key].name != h:
                key = f'{original_key}_{suffix}'
                suffix += 1
            imported_keys.append(key)
            imported_custom_keys[h] = key
            if key not in existing_custom:
                col = CustomColumn(
                    project_id=project_id,
                    version_id=version_id,
                    name=h,
                    key=key,
                    is_system=False,
                    is_visible=True,
                    width=150,
                    sort_order=max_order + 1
                )
                db.session.add(col)
                existing_custom[key] = col
                existing_custom_by_name[h] = col
                max_order += 1
        db.session.flush()

        # 导入后让表格列与 Excel 表头一致；执行结果仍保留为固定列。
        all_cols = CustomColumn.query.filter_by(
            project_id=project_id, version_id=version_id).all()
        system_cols = [c for c in all_cols if c.is_system]
        for c in system_cols:
            c.is_visible = c.key in system_indexes or c.key == 'status'
        for c in existing_custom.values():
            c.is_visible = c.key in imported_keys

        # 导入列的排序也按 Excel 表头排列；未出现在表头中的固定执行结果列放在最后。
        columns_by_key = {c.key: c for c in all_cols}
        imported_column_keys = []
        for _, header, system_key in mapped_headers:
            key = system_key or imported_custom_keys.get(header)
            if key and key in columns_by_key:
                if system_key:
                    columns_by_key[key].name = header
                columns_by_key[key].sort_order = len(imported_column_keys)
                imported_column_keys.append(key)
        next_order = len(imported_column_keys)
        for c in sorted(all_cols, key=lambda col: (col.key != 'status', col.sort_order, col.id)):
            if c.key not in imported_column_keys:
                c.sort_order = next_order
                next_order += 1

        # 导入数据
        created_count = 0
        next_number = next_case_number(project_id, version_id)
        # 保存 Excel 行号，后续用它把工作表中的合并范围映射回导入后的用例。
        vertical_merges = [merged for merged in worksheet_merges
                           if merged.min_row >= 2
                           and merged.min_col == merged.max_col
                           and merged.max_col <= len(headers)]
        merged_row_numbers = {
            row_number
            for merged in vertical_merges
            for row_number in range(merged.min_row, merged.max_row + 1)
        }

        data_rows = []
        image_row_numbers = {row_number for row_number, _ in imported_images_by_cell}
        for excel_row_number, row in enumerate(rows[1:], start=2):
            values = list(row[:len(headers)])
            # 合并单元格的非首行通常没有值；即使整行为空，也要保留为一条用例，
            # 否则无法还原 Excel 中的纵向合并关系。仅有浮动图片的行也必须保留，
            # 否则图片没有对应的用例可以保存。
            if (not any(cell.value is not None and str(cell.value).strip() for cell in values)
                    and excel_row_number not in merged_row_numbers
                    and excel_row_number not in image_row_numbers):
                continue
            data_rows.append((excel_row_number, values))

        # 追加导入默认放在底部，也可以由用户选择放在顶部。两种方式都
        # 通过 sort_order 插入，不直接改动已有用例的业务字段和合并关系。
        existing_cases = TestCase.query.filter_by(
            project_id=project_id, version_id=version_id
        ).all()
        existing_cases.sort(key=_case_display_sort_key)
        if import_position == 'top':
            insert_target_id = existing_cases[0].id if existing_cases else None
            insert_position = 'above' if insert_target_id else None
        else:
            insert_target_id = existing_cases[-1].id if existing_cases else None
            insert_position = 'below' if insert_target_id else None
        sort_orders = compute_sort_orders(
            project_id, version_id,
            target_id=insert_target_id,
            position=insert_position,
            count=len(data_rows)
        ) if data_rows else []
        imported_case_ids_by_row = {}
        imported_keys_by_column = {
            index + 1: (system_key or imported_custom_keys.get(header))
            for index, header, system_key in mapped_headers
        }
        for row_idx, (excel_row_number, row) in enumerate(data_rows):
            custom_fields = {}
            for idx, h in custom_cols:
                key = imported_custom_keys[h]
                custom_fields[key] = excel_cell_to_text(row[idx]) if idx < len(row) else ''

            values_by_system_key = {}
            for idx, header, system_key in mapped_headers:
                if system_key:
                    # 执行结果需要保持为纯文本供状态选择器识别，其余字段保留删除线。
                    values_by_system_key[system_key] = excel_cell_to_text(
                        row[idx], preserve_strike=system_key not in {'status'}
                    ) if idx < len(row) else ''

            title = values_by_system_key.get('title', '')
            status = '' if title_has_strikethrough(title) else normalize_status(
                values_by_system_key.get('status', '未执行')
            )

            case = TestCase(
                project_id=project_id,
                version_id=version_id,
                # 表格未填写编号时按导入顺序自动生成 1、2、3……；已有数据则从最大数字继续。
                case_no=values_by_system_key.get('case_no') or str(next_number),
                module=values_by_system_key.get('module', ''),
                title=title,
                precondition=values_by_system_key.get('precondition', ''),
                steps=values_by_system_key.get('steps', ''),
                expected_result=values_by_system_key.get('expected_result', ''),
                priority=values_by_system_key.get('priority', ''),
                status=status,
                remark=values_by_system_key.get('remark', ''),
                sort_order=sort_orders[row_idx]
            )
            case.set_custom_fields(custom_fields)
            db.session.add(case)
            db.session.flush()
            # Excel 图片是浮动对象，不会出现在 cell.value 中。将锚点所在的图片
            # 保存到当前用例，并在对应系统列/自定义列写入平台可识别的图片标签。
            for (image_row, image_column), image_items in imported_images_by_cell.items():
                if image_row != excel_row_number:
                    continue
                column_key = imported_keys_by_column.get(image_column)
                if not column_key:
                    continue
                image_markup = []
                for image_item in image_items:
                    image = CaseImage(
                        test_case_id=case.id,
                        filename=image_item['filename'],
                        image_data=image_item['image_data'],
                        mime_type=image_item['mime_type'],
                    )
                    db.session.add(image)
                    db.session.flush()
                    image_markup.append(
                        f'<img class="rich-content-image" '
                        f'data-image-id="{image.id}" '
                        f'src="/api/images/{image.id}/content" alt="图片">'
                    )
                if not image_markup:
                    continue
                markup = '<br>'.join(image_markup)
                if column_key in values_by_system_key:
                    current_value = values_by_system_key.get(column_key, '')
                    values_by_system_key[column_key] = (
                        f'{current_value}<br>{markup}' if current_value else markup
                    )
                    setattr(case, column_key, values_by_system_key[column_key])
                elif column_key in custom_fields:
                    current_value = custom_fields.get(column_key, '')
                    custom_fields[column_key] = (
                        f'{current_value}<br>{markup}' if current_value else markup
                    )
            case.set_custom_fields(custom_fields)
            imported_case_ids_by_row[excel_row_number] = case.id
            created_count += 1
            if not values_by_system_key.get('case_no'):
                next_number += 1

        # 自动还原 Excel 中同一列的纵向合并。横向合并无法映射到当前用例表的
        # “同一列跨行”模型，因此保留原数据但不创建错误的合并记录。
        for merged in vertical_merges:
            column_key = imported_keys_by_column.get(merged.min_col)
            # 用例编号按真实用例行编号，不能继承 Excel 中的纵向编号合并。
            if column_key == 'case_no':
                continue
            case_ids = [
                imported_case_ids_by_row[row_number]
                for row_number in range(merged.min_row, merged.max_row + 1)
                if row_number in imported_case_ids_by_row
            ]
            if not column_key or len(case_ids) < 2:
                continue
            already_merged = False
            for existing_merge in CaseMerge.query.filter_by(
                    project_id=project_id, version_id=version_id, column_key=column_key).all():
                if set(existing_merge.get_case_ids()).intersection(case_ids):
                    already_merged = True
                    break
            if not already_merged:
                imported_merge = CaseMerge(
                    project_id=project_id,
                    version_id=version_id,
                    column_key=column_key
                )
                imported_merge.set_case_ids(case_ids)
                db.session.add(imported_merge)

        # 导入后按真实用例行重置编号，Excel 中的合并行不参与计数。
        normalize_case_order(project_id, version_id, reset_numbers=True)
        db.session.commit()
        return jsonify({'success': True, 'data': {'imported': created_count}})
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(
            'Excel 导入失败：project_id=%s version_id=%s filename=%s',
            project_id, version_id, getattr(file, 'filename', ''),
        )
        return jsonify({'success': False, 'message': f'导入失败: {str(e)}'}), 500
    finally:
        if wb is not None:
            wb.close()
        if image_workbook is not None:
            image_workbook.close()
        if legacy_book is not None:
            legacy_book.release_resources()


# ------------------- 图片上传 -------------------
def detect_image_mime(image_data, stored_mime='', filename=''):
    """识别图片真实 MIME，兼容历史记录中的 application/octet-stream。"""
    stored = (stored_mime or '').split(';', 1)[0].strip().lower()
    if stored.startswith('image/'):
        return 'image/jpeg' if stored == 'image/jpg' else stored

    guessed = mimetypes.guess_type(str(filename or ''))[0] or ''
    if guessed.startswith('image/'):
        return guessed

    try:
        with PILImage.open(io.BytesIO(bytes(image_data or b''))) as image:
            image_format = (image.format or '').upper()
        format_mimes = {
            'PNG': 'image/png',
            'JPEG': 'image/jpeg',
            'JPG': 'image/jpeg',
            'GIF': 'image/gif',
            'WEBP': 'image/webp',
            'BMP': 'image/bmp',
            'TIFF': 'image/tiff',
        }
        if image_format in format_mimes:
            return format_mimes[image_format]
    except (OSError, TypeError, ValueError):
        pass
    return stored or 'application/octet-stream'


@bp.route('/api/cases/<int:case_id>/images', methods=['POST'])
def upload_image(case_id):
    case = TestCase.query.get_or_404(case_id)
    files = request.files.getlist('images')
    saved = []
    for file in files:
        if not file or not file.filename:
            continue
        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in ['.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp']:
            continue
        image_data = file.read()
        if not image_data:
            continue
        mime_type = detect_image_mime(image_data, file.mimetype, file.filename)
        img = CaseImage(
            test_case_id=case_id,
            filename=file.filename,
            image_data=image_data,
            mime_type=mime_type,
        )
        db.session.add(img)
        saved.append(img)
    db.session.commit()
    return jsonify({'success': True, 'data': [i.to_dict() for i in saved]})


@bp.route('/api/cases/<int:case_id>/images', methods=['GET'])
def get_images(case_id):
    images = CaseImage.query.filter_by(test_case_id=case_id).all()
    return jsonify({'success': True, 'data': [i.to_dict() for i in images]})


@bp.route('/api/images/<int:image_id>', methods=['DELETE'])
def delete_image(image_id):
    img = CaseImage.query.get_or_404(image_id)
    db.session.delete(img)
    db.session.commit()
    return jsonify({'success': True})


@bp.route('/api/images/<int:image_id>/content', methods=['GET'])
def serve_image_content(image_id):
    """从 MySQL 读取图片本体。"""
    img = CaseImage.query.get_or_404(image_id)
    if img.image_data:
        return send_file(
            io.BytesIO(bytes(img.image_data)),
            mimetype=detect_image_mime(img.image_data, img.mime_type, img.filename),
            download_name=img.filename or 'image',
            max_age=31536000,
        )
    return jsonify({'success': False, 'message': '图片内容不存在'}), 404


# ------------------- 定时全量备份与回滚 -------------------
