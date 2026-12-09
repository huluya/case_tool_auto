"""项目、版本及配置领域。

本模块维护“项目 -> 版本”主线，并承载与版本强相关的配置：需求记录、
系统列/自定义列、列顺序、固定表头和单元格合并。所有查询都先经过数据范围
判断，版本操作同时校验所属项目，避免切换项目时误读或修改其他版本。

用例的增删改、Excel 导入导出和执行总结位于 ``case_routes``；这里仅负责
项目/版本容器及其配置，保持领域边界清晰。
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
from .case_routes import normalize_case_order, status_for_case_title, detect_image_mime

bp = Blueprint('projects', __name__)

# ------------------- 项目 -------------------
@bp.route('/api/projects', methods=['GET'])
def get_projects():
    projects = Project.query.filter_by(data_scope=current_data_scope()).order_by(
        Project.sort_order.asc(), Project.id.asc()
    ).all()
    return jsonify({'success': True, 'data': [p.to_dict() for p in projects]})


@bp.route('/api/projects', methods=['POST'])
def create_project():
    data = request.json or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'success': False, 'message': '项目名称不能为空'}), 400
    if Project.query.filter_by(name=name).first():
        return jsonify({'success': False, 'message': '项目名称已存在'}), 400

    scope = current_data_scope()
    max_order = db.session.query(db.func.max(Project.sort_order)).filter_by(data_scope=scope).scalar()
    project = Project(
        name=name,
        description=data.get('description', ''),
        sort_order=(max_order if max_order is not None else -1) + 1,
        data_scope=scope,
    )
    db.session.add(project)
    db.session.flush()

    db.session.commit()

    return jsonify({'success': True, 'data': project.to_dict()})


@bp.route('/api/projects/order', methods=['POST'])
def update_project_order():
    """保存当前账号数据范围内的项目顺序。测试账号和管理员均可使用。"""
    data = request.json or {}
    orders = data.get('orders') or {}
    if not isinstance(orders, dict):
        return jsonify({'success': False, 'message': '项目排序数据格式错误'}), 400
    projects = Project.query.filter_by(data_scope=current_data_scope()).all()
    project_map = {str(project.id): project for project in projects}
    try:
        requested = []
        for project_id, order in orders.items():
            project = project_map.get(str(project_id))
            if project is not None:
                requested.append((int(order), project.id, project))
        requested.sort(key=lambda item: (item[0], item[1]))
        ordered_ids = {item[1] for item in requested}
        remaining = sorted(
            (project for project in projects if project.id not in ordered_ids),
            key=lambda project: (project.sort_order or 0, project.id),
        )
        for index, (_, _, project) in enumerate(requested):
            project.sort_order = index
        for index, project in enumerate(remaining, start=len(requested)):
            project.sort_order = index
        db.session.commit()
    except (TypeError, ValueError):
        db.session.rollback()
        return jsonify({'success': False, 'message': '项目排序值无效'}), 400
    return jsonify({'success': True, 'data': [
        project.to_dict()
        for project in sorted(projects, key=lambda item: (item.sort_order, item.id))
    ]})


@bp.route('/api/projects/<int:project_id>', methods=['PUT'])
def update_project(project_id):
    project = Project.query.get_or_404(project_id)
    data = request.json or {}
    name = (data.get('name') or '').strip()
    if name and name != project.name:
        if Project.query.filter_by(name=name).first():
            return jsonify({'success': False, 'message': '项目名称已存在'}), 400
        project.name = name
    project.description = data.get('description', project.description)
    db.session.commit()
    return jsonify({'success': True, 'data': project.to_dict()})


@bp.route('/api/projects/<int:project_id>', methods=['DELETE'])
def delete_project(project_id):
    data = request.json or {}
    if data.get('password') != config.DELETE_PASSWORD:
        return jsonify({'success': False, 'message': '删除密码错误'}), 403

    project = Project.query.get_or_404(project_id)
    db.session.delete(project)
    db.session.commit()
    return jsonify({'success': True})


# ------------------- 版本 -------------------
@bp.route('/api/projects/<int:project_id>/versions', methods=['GET'])
def get_versions(project_id):
    versions = Version.query.filter_by(project_id=project_id).order_by(Version.sort_order.asc(), Version.id.asc()).all()
    return jsonify({'success': True, 'data': [v.to_dict() for v in versions]})


@bp.route('/api/projects/<int:project_id>/versions', methods=['POST'])
def create_version(project_id):
    data = request.json or {}
    name = (data.get('version_name') or '').strip()
    if not name:
        return jsonify({'success': False, 'message': '版本名称不能为空'}), 400
    if Version.query.filter_by(project_id=project_id, version_name=name).first():
        return jsonify({'success': False, 'message': '该项目下版本名已存在'}), 400
    max_order = db.session.query(db.func.max(Version.sort_order)).filter_by(project_id=project_id).scalar()
    version = Version(project_id=project_id, version_name=name, sort_order=(max_order if max_order is not None else -1) + 1)
    db.session.add(version)
    db.session.flush()
    init_system_columns(project_id, version.id)
    db.session.commit()
    return jsonify({'success': True, 'data': version.to_dict()})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/copy', methods=['POST'])
def copy_version(project_id, version_id):
    data = request.json or {}
    source_project = Project.query.filter_by(
        id=project_id, data_scope=current_data_scope()
    ).first_or_404()
    target_project_id = data.get('target_project_id') or project_id
    target_project = Project.query.filter_by(
        id=target_project_id, data_scope=current_data_scope()
    ).first_or_404()
    source = Version.query.filter_by(id=version_id, project_id=source_project.id).first_or_404()
    init_system_columns(source_project.id, source.id)
    name = (data.get('version_name') or '').strip()
    if not name:
        return jsonify({'success': False, 'message': '副本名称不能为空'}), 400
    if Version.query.filter_by(project_id=target_project.id, version_name=name).first():
        return jsonify({'success': False, 'message': '目标项目下版本名已存在'}), 400

    max_order = db.session.query(db.func.max(Version.sort_order)).filter_by(project_id=target_project.id).scalar()
    new_version = Version(
        project_id=target_project.id,
        version_name=name,
        sort_order=(max_order if max_order is not None else -1) + 1,
        sticky_header=bool(source.sticky_header),
    )
    try:
        db.session.add(new_version)
        db.session.flush()
        summary_image_replacements = []
        for source_section in SummarySection.query.filter_by(
                project_id=source_project.id, version_id=source.id
        ).order_by(SummarySection.sort_order.asc(), SummarySection.id.asc()).all():
            copied_section = SummarySection(
                project_id=target_project.id,
                version_id=new_version.id,
                title=source_section.title,
                content=source_section.content,
                sort_order=source_section.sort_order,
            )
            db.session.add(copied_section)
            db.session.flush()
            for source_image in source_section.images:
                copied_image = SummarySectionImage(
                    summary_section_id=copied_section.id,
                    filename=source_image.filename,
                    image_data=bytes(source_image.image_data or b''),
                    mime_type=source_image.mime_type or 'application/octet-stream',
                )
                db.session.add(copied_image)
                summary_image_replacements.append((copied_section, source_image, copied_image))
        for source_column in query_version_columns(source_project.id, source.id):
                db.session.add(CustomColumn(
                project_id=target_project.id,
                version_id=new_version.id,
                name=source_column.name,
                key=source_column.key,
                is_system=source_column.is_system,
                is_visible=source_column.is_visible,
                    width=source_column.width,
                    sort_order=source_column.sort_order,
                text_align=source_column.text_align or 'left',
                aggregate_type=source_column.aggregate_type or '',
                priority_mode=source_column.priority_mode or 'codes',
                ))
        source_cases = TestCase.query.filter_by(project_id=source_project.id, version_id=source.id) \
            .order_by(TestCase.sort_order.asc(), TestCase.id.asc()).all()
        case_id_map = {}
        image_replacements = []
        for source_case in source_cases:
            copied_case = TestCase(
                project_id=target_project.id,
                version_id=new_version.id,
                case_no=source_case.case_no,
                module=source_case.module,
                title=source_case.title,
                precondition=source_case.precondition,
                steps=source_case.steps,
                expected_result=source_case.expected_result,
                priority=source_case.priority,
                status=status_for_case_title(source_case.title, source_case.status),
                remark=source_case.remark,
                custom_fields=source_case.custom_fields,
                sort_order=source_case.sort_order,
                row_height=source_case.row_height or 36,
            )
            db.session.add(copied_case)
            db.session.flush()
            case_id_map[source_case.id] = copied_case.id

            for source_image in source_case.images:
                image_data = source_image.image_data
                if not image_data:
                    continue
                copied_image = CaseImage(
                    test_case_id=copied_case.id,
                    filename=source_image.filename,
                    image_data=image_data,
                    mime_type=source_image.mime_type or 'application/octet-stream',
                )
                db.session.add(copied_image)
                image_replacements.append((copied_case, source_image, copied_image))

        db.session.flush()
        for copied_section, source_image, copied_image in summary_image_replacements:
            copied_content = copied_section.content or ''
            copied_content = re.sub(
                r'(data-summary-image-id\s*=\s*["\'])' + str(source_image.id) + r'(["\'])',
                lambda match: match.group(1) + str(copied_image.id) + match.group(2),
                copied_content,
                flags=re.IGNORECASE,
            )
            copied_content = re.sub(
                r'(/api/summary-images/)' + str(source_image.id) + r'(/content\b)',
                lambda match: match.group(1) + str(copied_image.id) + match.group(2),
                copied_content,
                flags=re.IGNORECASE,
            )
            copied_section.content = copied_content
        # 图片可能位于自定义列，不只是备注列；复制版本时统一修正所有字段。
        for copied_case in [case for case in TestCase.query.filter_by(
                project_id=target_project.id, version_id=new_version.id).all()]:
            copied_images = list(copied_case.images or [])
            fallback_index = [0]
            for field in ('module', 'title', 'precondition', 'steps',
                          'expected_result', 'remark'):
                setattr(copied_case, field, normalize_case_image_markup(
                    getattr(copied_case, field) or '', copied_images, fallback_index
                ))
            custom = copied_case.get_custom_fields()
            copied_case.set_custom_fields({
                key: normalize_case_image_markup(value, copied_images, fallback_index)
                for key, value in custom.items()
            })

        for source_merge in CaseMerge.query.filter_by(project_id=source_project.id, version_id=source.id).all():
            copied_ids = [case_id_map[case_id] for case_id in source_merge.get_case_ids() if case_id in case_id_map]
            if len(copied_ids) >= 2:
                copied_merge = CaseMerge(
                    project_id=target_project.id,
                    version_id=new_version.id,
                    column_key=source_merge.column_key,
                )
                copied_merge.set_case_ids(copied_ids)
                db.session.add(copied_merge)

        source_requirements = Requirement.query.filter_by(
            project_id=source_project.id, version_id=source.id
        ).order_by(Requirement.sort_order.asc(), Requirement.id.asc()).all()
        for source_requirement in source_requirements:
            copied_requirement = Requirement(
                project_id=target_project.id,
                version_id=new_version.id,
                title=source_requirement.title,
                record_type=source_requirement.record_type,
                content=source_requirement.content,
                table_data=source_requirement.table_data,
                sort_order=source_requirement.sort_order,
            )
            db.session.add(copied_requirement)
            db.session.flush()
            copied_image_ids = {}
            for source_image in source_requirement.images:
                copied_image = RequirementImage(
                    requirement_id=copied_requirement.id,
                    filename=source_image.filename,
                    image_data=bytes(source_image.image_data or b''),
                    mime_type=source_image.mime_type or 'application/octet-stream',
                )
                db.session.add(copied_image)
                db.session.flush()
                copied_image_ids[source_image.id] = copied_image.id
            copied_file_ids = {}
            for source_file in source_requirement.files:
                copied_file = RequirementFile(
                    requirement_id=copied_requirement.id,
                    filename=source_file.filename,
                    file_data=bytes(source_file.file_data or b''),
                    mime_type=source_file.mime_type or 'application/octet-stream',
                    file_size=source_file.file_size or 0,
                )
                db.session.add(copied_file)
                db.session.flush()
                copied_file_ids[source_file.id] = copied_file.id

            # 需求正文里的图片/文件链接指向旧记录，副本必须改为新附件 ID。
            copied_content = source_requirement.content or ''
            for source_id, copied_id in copied_image_ids.items():
                copied_content = re.sub(
                    r'(data-requirement-image-id\s*=\s*["\'])' + str(source_id) + r'(["\'])',
                    lambda match: match.group(1) + str(copied_id) + match.group(2),
                    copied_content,
                    flags=re.IGNORECASE,
                )
                copied_content = re.sub(
                    r'(/api/requirement-images/)' + str(source_id) + r'(/content\b)',
                    lambda match: match.group(1) + str(copied_id) + match.group(2),
                    copied_content,
                    flags=re.IGNORECASE,
                )
            for source_id, copied_id in copied_file_ids.items():
                copied_content = re.sub(
                    r'(data-requirement-file-id\s*=\s*["\'])' + str(source_id) + r'(["\'])',
                    lambda match: match.group(1) + str(copied_id) + match.group(2),
                    copied_content,
                    flags=re.IGNORECASE,
                )
                copied_content = re.sub(
                    r'(/api/requirement-files/)' + str(source_id) + r'(/content\b)',
                    lambda match: match.group(1) + str(copied_id) + match.group(2),
                    copied_content,
                    flags=re.IGNORECASE,
                )
            copied_requirement.content = copied_content

        db.session.commit()
        return jsonify({'success': True, 'data': {
            'version': new_version.to_dict(),
            'copied_cases': len(source_cases),
            'copied_requirements': len(source_requirements),
        }})
    except Exception as exc:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'创建版本副本失败: {str(exc)}'}), 500


@bp.route('/api/projects/<int:project_id>/versions/order', methods=['POST'])
def update_version_order(project_id):
    data = request.json or {}
    orders = data.get('orders') or {}
    if not isinstance(orders, dict):
        return jsonify({'success': False, 'message': '版本排序数据格式错误'}), 400

    versions = Version.query.filter_by(project_id=project_id).all()
    version_map = {str(version.id): version for version in versions}
    try:
        requested = []
        for version_id, order in orders.items():
            version = version_map.get(str(version_id))
            if version is not None:
                requested.append((int(order), version.id, version))
        requested.sort(key=lambda item: (item[0], item[1]))
        ordered_ids = {item[1] for item in requested}
        remaining = sorted((version for version in versions if version.id not in ordered_ids),
                           key=lambda version: (version.sort_order or 0, version.id))
        for index, (_, _, version) in enumerate(requested):
            version.sort_order = index
        for index, version in enumerate(remaining, start=len(requested)):
            version.sort_order = index
        db.session.commit()
    except (TypeError, ValueError):
        db.session.rollback()
        return jsonify({'success': False, 'message': '版本排序值无效'}), 400
    return jsonify({'success': True, 'data': [v.to_dict() for v in sorted(versions, key=lambda v: (v.sort_order, v.id))]})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>', methods=['PUT'])
def update_version(project_id, version_id):
    version = Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    data = request.json or {}
    name = (data.get('version_name') or '').strip()
    if not name:
        return jsonify({'success': False, 'message': '版本名称不能为空'}), 400
    if Version.query.filter(
        Version.project_id == project_id,
        Version.version_name == name,
        Version.id != version_id,
    ).first():
        return jsonify({'success': False, 'message': '该项目下版本名已存在'}), 400
    version.version_name = name
    db.session.commit()
    return jsonify({'success': True, 'data': version.to_dict()})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/sticky-header', methods=['PUT'])
def update_version_sticky_header(project_id, version_id):
    """保存当前版本的列标题固定开关。

    这是列设置的一部分，普通可编辑账号也需要能够修改，因此不复用
    仅管理员可用的版本名称编辑接口。
    """
    version = Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    data = request.json or {}
    if 'sticky_header' not in data:
        return jsonify({'success': False, 'message': '列标题固定设置不能为空'}), 400
    value = data.get('sticky_header')
    if isinstance(value, str):
        value = value.strip().lower() in {'1', 'true', 'yes', 'on'}
    version.sticky_header = bool(value)
    db.session.commit()
    return jsonify({'success': True, 'data': version.to_dict()})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>', methods=['DELETE'])
def delete_version(project_id, version_id):
    data = request.json or {}
    if data.get('password') != config.DELETE_PASSWORD:
        return jsonify({'success': False, 'message': '删除密码错误'}), 403

    version = Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    db.session.delete(version)
    db.session.commit()
    return jsonify({'success': True})


# ------------------- 版本需求记录 -------------------
REQUIREMENT_TYPES = {'memo', 'text', 'table', 'image'}


def requirement_table_data(value):
    """只保留二维字符串数组，避免需求表格数据混入任意对象。"""
    if isinstance(value, str):
        try:
            value = json.loads(value or '[]')
        except (TypeError, ValueError):
            value = []
    if not isinstance(value, list):
        return []
    rows = []
    for row in value:
        if not isinstance(row, list):
            continue
        rows.append([str(cell or '') for cell in row])
    return rows


def requirement_for_scope(requirement_id):
    return Requirement.query.get_or_404(requirement_id)


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/requirements', methods=['GET'])
def get_requirements(project_id, version_id):
    Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    records = Requirement.query.filter_by(
        project_id=project_id, version_id=version_id
    ).order_by(Requirement.sort_order.asc(), Requirement.id.asc()).all()
    return jsonify({'success': True, 'data': [record.to_dict() for record in records]})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/requirements', methods=['POST'])
def create_requirement(project_id, version_id):
    Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    data = request.json or {}
    title = (data.get('title') or '').strip()
    # 新建需求默认使用备忘录正文；保留显式传入的旧类型，兼容历史接口调用。
    record_type = str(data.get('record_type') or 'memo').strip().lower()
    if not title:
        return jsonify({'success': False, 'message': '需求标题不能为空'}), 400
    if record_type not in REQUIREMENT_TYPES:
        return jsonify({'success': False, 'message': '需求记录类型不支持'}), 400
    max_order = db.session.query(db.func.max(Requirement.sort_order)).filter_by(
        project_id=project_id, version_id=version_id
    ).scalar()
    record = Requirement(
        project_id=project_id,
        version_id=version_id,
        title=title,
        record_type=record_type,
        content=str(data.get('content') or ''),
        sort_order=(max_order if max_order is not None else -1) + 1,
    )
    record.set_table_data(requirement_table_data(data.get('table_data', [])))
    db.session.add(record)
    db.session.commit()
    return jsonify({'success': True, 'data': record.to_dict()})


@bp.route('/api/requirements/<int:requirement_id>', methods=['PUT'])
def update_requirement(requirement_id):
    record = requirement_for_scope(requirement_id)
    data = request.json or {}
    if 'title' in data:
        title = (data.get('title') or '').strip()
        if not title:
            return jsonify({'success': False, 'message': '需求标题不能为空'}), 400
        record.title = title
    if 'record_type' in data:
        record_type = str(data.get('record_type') or '').strip().lower()
        if record_type not in REQUIREMENT_TYPES:
            return jsonify({'success': False, 'message': '需求记录类型不支持'}), 400
        record.record_type = record_type
    if 'content' in data:
        record.content = str(data.get('content') or '')
    if 'table_data' in data:
        record.set_table_data(requirement_table_data(data.get('table_data')))
    db.session.commit()
    return jsonify({'success': True, 'data': record.to_dict()})


@bp.route('/api/requirements/<int:requirement_id>', methods=['DELETE'])
def delete_requirement(requirement_id):
    record = requirement_for_scope(requirement_id)
    db.session.delete(record)
    db.session.commit()
    return jsonify({'success': True})


@bp.route('/api/requirements/<int:requirement_id>/images', methods=['GET'])
def get_requirement_images(requirement_id):
    record = requirement_for_scope(requirement_id)
    return jsonify({'success': True, 'data': [image.to_dict() for image in record.images]})


@bp.route('/api/requirements/<int:requirement_id>/images', methods=['POST'])
def upload_requirement_images(requirement_id):
    record = requirement_for_scope(requirement_id)
    files = request.files.getlist('images') or request.files.getlist('file')
    if not files:
        return jsonify({'success': False, 'message': '未上传图片'}), 400
    created = []
    for file in files:
        image_data = file.read()
        mime_type = detect_image_mime(image_data, file.mimetype, file.filename)
        if not image_data or not mime_type.startswith('image/'):
            continue
        image = RequirementImage(
            requirement_id=record.id,
            filename=secure_filename(file.filename or '需求图片') or '需求图片',
            image_data=image_data,
            mime_type=mime_type,
        )
        db.session.add(image)
        created.append(image)
    if not created:
        return jsonify({'success': False, 'message': '未找到有效图片'}), 400
    db.session.commit()
    return jsonify({'success': True, 'data': [image.to_dict() for image in created]})


@bp.route('/api/requirement-images/<int:image_id>/content', methods=['GET'])
def get_requirement_image_content(image_id):
    image = RequirementImage.query.get_or_404(image_id)
    return send_file(
        io.BytesIO(bytes(image.image_data)),
        mimetype=detect_image_mime(image.image_data, image.mime_type, image.filename),
    )


@bp.route('/api/requirement-images/<int:image_id>', methods=['DELETE'])
def delete_requirement_image(image_id):
    image = RequirementImage.query.get_or_404(image_id)
    db.session.delete(image)
    db.session.commit()
    return jsonify({'success': True})


def uploaded_requirement_filename(filename):
    """保留需求附件的真实扩展名和名称，同时去掉客户端路径。"""
    raw_name = str(filename or '').replace('\x00', '').replace('\r', '').replace('\n', '').strip()
    raw_name = re.split(r'[\\/]', raw_name)[-1].strip()
    return raw_name[:255] or '需求文件'


@bp.route('/api/requirements/<int:requirement_id>/files', methods=['GET'])
def get_requirement_files(requirement_id):
    record = requirement_for_scope(requirement_id)
    return jsonify({'success': True, 'data': [file.to_dict() for file in record.files]})


@bp.route('/api/requirements/<int:requirement_id>/files', methods=['POST'])
def upload_requirement_files(requirement_id):
    """接收任意类型的需求文件，不按扩展名或 MIME 类型拦截。"""
    record = requirement_for_scope(requirement_id)
    files = request.files.getlist('files') or request.files.getlist('file')
    if not files:
        return jsonify({'success': False, 'message': '未上传文件'}), 400
    created = []
    for uploaded in files:
        filename = uploaded_requirement_filename(uploaded.filename)
        file_data = uploaded.read()
        if file_data is None:
            continue
        mime_type = (
            uploaded.mimetype
            or mimetypes.guess_type(filename)[0]
            or 'application/octet-stream'
        )[:100]
        file_record = RequirementFile(
            requirement_id=record.id,
            filename=filename,
            file_data=file_data,
            mime_type=mime_type,
            file_size=len(file_data),
        )
        db.session.add(file_record)
        created.append(file_record)
    if not created:
        return jsonify({'success': False, 'message': '未找到有效文件'}), 400
    db.session.commit()
    return jsonify({'success': True, 'data': [file.to_dict() for file in created]})


@bp.route('/api/requirement-files/<int:file_id>/content', methods=['GET'])
def get_requirement_file_content(file_id):
    file_record = RequirementFile.query.get_or_404(file_id)
    response = send_file(
        io.BytesIO(bytes(file_record.file_data or b'')),
        mimetype=file_record.mime_type or 'application/octet-stream',
        as_attachment=True,
        download_name=file_record.filename or '需求文件',
    )
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@bp.route('/api/requirement-files/<int:file_id>', methods=['DELETE'])
def delete_requirement_file(file_id):
    file_record = RequirementFile.query.get_or_404(file_id)
    db.session.delete(file_record)
    db.session.commit()
    return jsonify({'success': True})


# ------------------- 自定义列 -------------------
@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/columns', methods=['GET'])
def get_columns(project_id, version_id):
    Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    init_system_columns(project_id, version_id)
    columns = query_version_columns(project_id, version_id)
    return jsonify({'success': True, 'data': [c.to_dict() for c in columns]})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/columns', methods=['POST'])
def add_column(project_id, version_id):
    Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    data = request.json or {}
    name = (data.get('name') or '').strip()
    key = (data.get('key') or '').strip()
    if not name or not key:
        return jsonify({'success': False, 'message': '列名和字段标识不能为空'}), 400
    if not key.isidentifier():
        return jsonify({'success': False, 'message': '字段标识需为合法标识符'}), 400
    aggregate_type = str(data.get('aggregate_type') or '').strip().lower()
    if aggregate_type not in {'', 'sum'}:
        return jsonify({'success': False, 'message': '统计类型无效'}), 400
    if CustomColumn.query.filter_by(project_id=project_id, version_id=version_id, key=key).first():
        return jsonify({'success': False, 'message': '字段标识已存在'}), 400

    max_order = db.session.query(db.func.max(CustomColumn.sort_order)).filter_by(
        project_id=project_id, version_id=version_id
    ).scalar() or 0
    col = CustomColumn(
        project_id=project_id,
        version_id=version_id,
        name=name,
        key=key,
        is_system=False,
        is_visible=True,
        width=int(data.get('width', 150)),
        sort_order=max_order + 1,
        aggregate_type=aggregate_type
    )
    db.session.add(col)
    db.session.commit()
    return jsonify({'success': True, 'data': col.to_dict()})


@bp.route('/api/columns/<int:column_id>', methods=['PUT'])
def update_column(column_id):
    col = CustomColumn.query.get_or_404(column_id)
    data = request.json or {}
    convert_to_system = (data.get('convert_to_system') or '').strip()
    system_def = next((item for item in SYSTEM_COLUMNS if item['key'] == convert_to_system), None)
    if convert_to_system:
        if col.is_system:
            return jsonify({'success': False, 'message': '系统列无需转换'}), 400
        if not system_def:
            return jsonify({'success': False, 'message': '目标系统列不存在'}), 400
        target = CustomColumn.query.filter_by(
            project_id=col.project_id, version_id=col.version_id,
            key=convert_to_system, is_system=True
        ).first()
        if not target:
            target = CustomColumn(
                project_id=col.project_id,
                version_id=col.version_id,
                name=system_def['name'],
                key=system_def['key'],
                is_system=True,
                is_visible=col.is_visible,
                width=system_def['width'],
                sort_order=col.sort_order,
                text_align=col.text_align or 'left',
            )
            db.session.add(target)
            db.session.flush()
        for case in TestCase.query.filter_by(
                project_id=col.project_id, version_id=col.version_id).all():
            custom = case.get_custom_fields()
            if col.key in custom:
                setattr(case, convert_to_system, custom[col.key])
                custom.pop(col.key, None)
                case.set_custom_fields(custom)
        db.session.delete(col)
        db.session.commit()
        return jsonify({'success': True, 'data': target.to_dict()})
    if 'name' in data:
        name = str(data.get('name') or '').strip()
        if not name:
            return jsonify({'success': False, 'message': '列名称不能为空'}), 400
        duplicate = CustomColumn.query.filter(
            CustomColumn.project_id == col.project_id,
            CustomColumn.version_id == col.version_id,
            CustomColumn.name == name,
            CustomColumn.id != col.id,
        ).first()
        if duplicate:
            return jsonify({'success': False, 'message': '当前版本已存在同名列'}), 400
        col.name = name
    if 'is_visible' in data:
        col.is_visible = bool(data['is_visible'])
    if 'width' in data:
        col.width = int(data['width'])
    if 'sort_order' in data:
        col.sort_order = int(data['sort_order'])
    if 'text_align' in data:
        text_align = (data.get('text_align') or '').strip().lower()
        if text_align not in {'left', 'center', 'right'}:
            return jsonify({'success': False, 'message': '对齐方式无效'}), 400
        col.text_align = text_align
    if 'aggregate_type' in data:
        aggregate_type = str(data.get('aggregate_type') or '').strip().lower()
        if aggregate_type not in {'', 'sum'}:
            return jsonify({'success': False, 'message': '统计类型无效'}), 400
        if col.is_system and aggregate_type:
            return jsonify({'success': False, 'message': '系统列不能设置为数字求和列'}), 400
        col.aggregate_type = aggregate_type
    if 'priority_mode' in data:
        priority_mode = str(data.get('priority_mode') or '').strip().lower()
        if not (col.is_system and col.key == 'priority'):
            return jsonify({'success': False, 'message': '只有优先级系统列支持显示方式'}), 400
        if priority_mode not in PRIORITY_DISPLAY_MODES:
            return jsonify({'success': False, 'message': '优先级显示方式无效'}), 400
        col.priority_mode = priority_mode
    db.session.commit()
    return jsonify({'success': True, 'data': col.to_dict()})


@bp.route('/api/columns/<int:column_id>', methods=['DELETE'])
def delete_column(column_id):
    col = CustomColumn.query.get_or_404(column_id)
    if col.is_system and col.key == 'status':
        return jsonify({'success': False, 'message': '执行结果列为固定列，不可删除'}), 400
    db.session.delete(col)
    db.session.commit()
    return jsonify({'success': True})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/columns/order', methods=['POST'])
def update_columns_order(project_id, version_id):
    Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    data = request.json or {}
    orders = data.get('orders', {})
    assigned_ids = set()
    next_order = 0
    for col_id, order in orders.items():
        col = CustomColumn.query.filter_by(
            id=col_id, project_id=project_id, version_id=version_id
        ).first()
        if col:
            col.sort_order = int(order)
            assigned_ids.add(col.id)
            next_order = max(next_order, int(order) + 1)
    # 重新压紧排序值，但保留编辑模式下用户拖动后的实际顺序。
    columns = CustomColumn.query.filter_by(
        project_id=project_id, version_id=version_id
    ).all()
    remaining = [column for column in columns if column.id not in assigned_ids]
    remaining.sort(key=lambda column: (
        column.sort_order if column.sort_order is not None else 0,
        column.id or 0,
    ))
    for column in remaining:
        column.sort_order = next_order
        next_order += 1
    columns.sort(key=lambda column: (
        column.sort_order if column.sort_order is not None else 0,
        column.id or 0,
    ))
    for index, column in enumerate(columns):
        column.sort_order = index
    db.session.commit()
    return jsonify({'success': True})


# ------------------- 合并单元格 -------------------
def _normalized_module_key(case):
    """返回用于模块合并比较的显示文本。"""
    # 模块列虽然通常是纯文本，但历史数据可能带有简单 HTML 格式；按实际显示文本
    # 比较，避免同一模块因编辑器标签不同而无法自动合并。
    value = re.sub(r'<[^>]+>', ' ', str(case.module or ''))
    return ' '.join(html.unescape(value).split())


def _build_module_merge_groups(cases, old_merges):
    """按当前顺序生成模块合并范围，并保留已有的整块合并。

    合并单元格通常只把模块文字保存在首行，后续成员的 ``module`` 字段为空。
    因此不能只读取每条物理用例自身的模块值，否则重复执行模块合并会把旧范围
    当成“首行有值、后面都是空值”，进而拆掉原合并。
    """
    ordered_cases = list(cases)
    case_by_id = {case.id: case for case in ordered_cases}
    positions = {case.id: index for index, case in enumerate(ordered_cases)}
    merged_module_keys = {}

    for merge in old_merges:
        member_ids = [case_id for case_id in merge.get_case_ids() if case_id in positions]
        member_ids.sort(key=positions.get)
        if len(member_ids) < 2:
            continue
        existing_key = next(
            (_normalized_module_key(case_by_id[case_id]) for case_id in member_ids
             if _normalized_module_key(case_by_id[case_id])),
            '',
        )
        if not existing_key:
            continue
        for case_id in member_ids:
            merged_module_keys[case_id] = existing_key

    groups = []
    current_group = []
    previous_key = ''
    for case in ordered_cases:
        current_key = merged_module_keys.get(case.id) or _normalized_module_key(case)
        if current_key and current_group and current_key == previous_key:
            current_group.append(case)
            continue
        if len(current_group) >= 2:
            groups.append(current_group)
        current_group = [case] if current_key else []
        previous_key = current_key
    if len(current_group) >= 2:
        groups.append(current_group)
    return groups


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/merges', methods=['POST'])
def create_merge(project_id, version_id):
    data = request.json or {}
    column_key = (data.get('column_key') or '').strip()
    case_ids = data.get('case_ids') or []
    if column_key == 'case_no':
        return jsonify({'success': False, 'message': '用例编号按实际用例行自动编号，不参与合并'}), 400
    version = Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    column = CustomColumn.query.filter_by(
        project_id=project_id, version_id=version_id, key=column_key
    ).first()
    if not column:
        return jsonify({'success': False, 'message': '列不存在'}), 400
    try:
        case_ids = list(dict.fromkeys(int(case_id) for case_id in case_ids))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '合并范围无效'}), 400
    if len(case_ids) < 2:
        return jsonify({'success': False, 'message': '至少选择同一列的两个连续单元格'}), 400

    cases = TestCase.query.filter(
        TestCase.project_id == project_id,
        TestCase.version_id == version.id,
        TestCase.id.in_(case_ids)
    ).order_by(TestCase.sort_order.asc(), TestCase.id.asc()).all()
    if len(cases) != len(case_ids):
        return jsonify({'success': False, 'message': '合并单元格必须来自当前版本'}), 400
    all_cases = TestCase.query.filter_by(project_id=project_id, version_id=version_id) \
        .order_by(TestCase.sort_order.asc(), TestCase.id.asc()).all()
    positions = [all_cases.index(case) for case in cases]
    if positions != list(range(min(positions), max(positions) + 1)):
        return jsonify({'success': False, 'message': '只能合并同一列的连续单元格'}), 400

    for merge in CaseMerge.query.filter_by(project_id=project_id, version_id=version_id, column_key=column_key).all():
        if set(merge.get_case_ids()).intersection(case_ids):
            return jsonify({'success': False, 'message': '选中的单元格已经合并'}), 400

    merge = CaseMerge(project_id=project_id, version_id=version_id, column_key=column_key)
    merge.set_case_ids([case.id for case in cases])
    db.session.add(merge)
    db.session.flush()
    normalize_case_order(project_id, version_id, reset_numbers=True)
    db.session.commit()
    return jsonify({'success': True, 'data': merge.to_dict()})


@bp.route('/api/merges/<int:merge_id>', methods=['DELETE'])
def delete_merge(merge_id):
    merge = CaseMerge.query.get_or_404(merge_id)
    project_id, version_id = merge.project_id, merge.version_id
    db.session.delete(merge)
    db.session.flush()
    normalize_case_order(project_id, version_id, reset_numbers=True)
    db.session.commit()
    return jsonify({'success': True})


@bp.route('/api/projects/<int:project_id>/versions/<int:version_id>/merges/module', methods=['POST'])
def merge_same_modules(project_id, version_id):
    """按当前版本列表顺序合并连续且同名的模块单元格。

    这是版本级操作，只重建 ``module`` 列的合并记录。相同模块名如果被其他模块
    分隔，不会跨行合并；空模块也不会被合并。重复点击按钮会先清理旧的模块合并，
    再按当前用例顺序重新计算，避免插入/排序后残留旧范围。
    """
    version = Version.query.filter_by(id=version_id, project_id=project_id).first_or_404()
    init_system_columns(project_id, version_id)
    module_column = CustomColumn.query.filter_by(
        project_id=project_id, version_id=version_id,
        key='module', is_system=True,
    ).first()
    if not module_column:
        return jsonify({'success': False, 'message': '当前版本不存在模块系统列'}), 400

    cases = TestCase.query.filter_by(
        project_id=project_id, version_id=version.id
    ).order_by(TestCase.sort_order.asc(), TestCase.id.asc()).all()

    # 合并单元格只在第一条物理用例上保留模块内容，其余成员的 module
    # 字段通常为空。若直接按 case.module 重新计算，重复点击“模块合并”
    # 就会把原来的整块合并识别成“一条有名称 + 多条空名称”，随后清掉
    # 合并关系，页面便会出现大量空模块行。先读取旧合并范围，把范围内
    # 第一条有效模块名映射给所有成员，再进行连续分组。
    old_merges = CaseMerge.query.filter_by(
        project_id=project_id, version_id=version_id, column_key='module'
    ).all()
    groups = _build_module_merge_groups(cases, old_merges)

    # 只有在新范围计算完成后才清理旧记录，避免异常时先删掉用户已有的
    # 合并关系。对已合并的整块模块，下面会按原成员范围重新建立同一块，
    # 不会拆成空行。
    for merge in old_merges:
        db.session.delete(merge)
    db.session.flush()
    for group in groups:
        merge = CaseMerge(
            project_id=project_id,
            version_id=version_id,
            column_key='module',
        )
        merge.set_case_ids([case.id for case in group])
        db.session.add(merge)
    db.session.commit()
    return jsonify({'success': True, 'data': {
        'merged_groups': len(groups),
        'merged_cases': sum(len(group) for group in groups),
        'cleared_merges': len(old_merges),
    }})
