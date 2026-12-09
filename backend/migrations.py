"""数据库兼容迁移与初始化命令。

项目已经存在真实 MySQL 数据时，不能依赖 ``create_all`` 自动修改已有表，
因此这里使用幂等的 ``ALTER TABLE``/数据补齐逻辑：字段存在时跳过，缺失时补上，
再把排序、行高、列对齐、求和方式等历史数据补齐为可用默认值。

迁移函数只处理结构兼容和必要的默认值，不负责删除项目、版本、用例或图片；
数据库恢复则完全由 ``backup`` 模块负责。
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


from .core import create_database, initialize_auth_data

def migrate_sort_order():
    """为已有数据补充排序字段，并将图片存储字段升级到数据库。"""
    try:
        with db.engine.connect() as conn:
            for column, definition in (
                ('precondition', "TEXT"),
                ('expected_result', "TEXT"),
                ('priority', "VARCHAR(50) DEFAULT ''"),
            ):
                try:
                    conn.execute(text(f"ALTER TABLE test_cases ADD COLUMN {column} {definition}"))
                except Exception:
                    pass  # 字段已存在
            try:
                conn.execute(text("ALTER TABLE custom_columns ADD COLUMN text_align VARCHAR(10) NOT NULL DEFAULT 'left'"))
            except Exception:
                pass  # 字段已存在
            conn.execute(text("UPDATE custom_columns SET text_align = 'left' WHERE text_align IS NULL OR text_align = ''"))
            try:
                conn.execute(text("ALTER TABLE custom_columns ADD COLUMN aggregate_type VARCHAR(20) NOT NULL DEFAULT ''"))
            except Exception:
                pass  # 字段已存在
            conn.execute(text("UPDATE custom_columns SET aggregate_type = '' WHERE aggregate_type IS NULL"))
            try:
                conn.execute(text("ALTER TABLE custom_columns ADD COLUMN priority_mode VARCHAR(20) NOT NULL DEFAULT 'codes'"))
            except Exception:
                pass  # 字段已存在
            conn.execute(text("UPDATE custom_columns SET priority_mode = 'codes' WHERE priority_mode IS NULL OR priority_mode = ''"))
            try:
                conn.execute(text("ALTER TABLE test_cases ADD COLUMN sort_order INT DEFAULT 0"))
            except Exception:
                pass  # 字段已存在
            try:
                conn.execute(text("ALTER TABLE test_cases ADD COLUMN row_height INT NOT NULL DEFAULT 36"))
            except Exception:
                pass  # 字段已存在
            conn.execute(text("UPDATE test_cases SET row_height = 36 WHERE row_height IS NULL OR row_height < 24"))
            conn.execute(text("UPDATE test_cases SET sort_order = id * 1000 WHERE sort_order IS NULL OR sort_order = 0"))
            version_sort_added = False
            try:
                conn.execute(text("ALTER TABLE versions ADD COLUMN sort_order INT DEFAULT 0"))
                version_sort_added = True
            except Exception:
                pass  # 字段已存在
            project_sort_added = False
            try:
                conn.execute(text("ALTER TABLE projects ADD COLUMN sort_order INT NOT NULL DEFAULT 0"))
                project_sort_added = True
            except Exception:
                pass  # 字段已存在
            # 新上传图片保存为 MySQL LONGBLOB。
            for column, definition in (
                ('image_data', "LONGBLOB NULL"),
                ('mime_type', "VARCHAR(100) NOT NULL DEFAULT 'application/octet-stream'"),
            ):
                try:
                    conn.execute(text(f"ALTER TABLE case_images ADD COLUMN {column} {definition}"))
                except Exception:
                    pass  # 字段已存在
            # 首次迁移时保持原来按创建时间倒序的显示顺序；后续启动不触碰用户排序。
            if version_sort_added:
                rows = conn.execute(text(
                    "SELECT id FROM versions ORDER BY created_at DESC, id DESC"
                )).fetchall()
                for offset, row in enumerate(rows):
                    conn.execute(text("UPDATE versions SET sort_order = :sort_order WHERE id = :id"),
                                 {'sort_order': offset, 'id': row[0]})
            if project_sort_added:
                rows = conn.execute(text(
                    "SELECT id FROM projects ORDER BY created_at DESC, id DESC"
                )).fetchall()
                for offset, row in enumerate(rows):
                    conn.execute(text("UPDATE projects SET sort_order = :sort_order WHERE id = :id"),
                                 {'sort_order': offset, 'id': row[0]})
            conn.commit()
    except Exception as e:
        current_app.logger.warning('sort_order 迁移提示: %s', e)
    migrate_version_columns()


def migrate_version_columns():
    """把历史项目级列迁移为版本级列，并修复导入造成的跨版本覆盖。"""
    try:
        with db.engine.begin() as conn:
            try:
                conn.execute(text(
                    "ALTER TABLE custom_columns ADD COLUMN version_id INT NULL AFTER project_id"
                ))
            except Exception:
                pass  # 字段已存在

        db.session.expire_all()
        versions_by_project = {}
        for version in Version.query.order_by(Version.project_id, Version.sort_order, Version.id).all():
            versions_by_project.setdefault(version.project_id, []).append(version)

        for project_id, versions in versions_by_project.items():
            legacy = CustomColumn.query.filter_by(
                project_id=project_id, version_id=None
            ).order_by(CustomColumn.sort_order.asc(), CustomColumn.id.asc()).all()
            if not legacy:
                continue

            # 导入 CAN 表格前，旧版本没有自定义字段；当前遗留列中带有
            # 自定义列时，将其保留给拥有自定义数据的版本，其他版本恢复系统列。
            custom_case_counts = {
                version.id: TestCase.query.filter(
                    TestCase.project_id == project_id,
                    TestCase.version_id == version.id,
                    TestCase.custom_fields.isnot(None),
                    TestCase.custom_fields != '{}',
                ).count()
                for version in versions
            }
            imported_version = max(
                versions,
                key=lambda version: custom_case_counts.get(version.id, 0)
            ) if versions else None
            has_custom_legacy = any(not column.is_system for column in legacy)

            if imported_version and has_custom_legacy and custom_case_counts.get(imported_version.id, 0):
                # 当前数据库中这批遗留列就是 CAN 导入产生的列配置。
                for column in legacy:
                    column.version_id = imported_version.id
                for version in versions:
                    if version.id == imported_version.id:
                        continue
                    for index, system in enumerate(SYSTEM_COLUMNS):
                        db.session.add(CustomColumn(
                            project_id=project_id,
                            version_id=version.id,
                            name=system['name'],
                            key=system['key'],
                            is_system=True,
                            is_visible=True,
                            width=system['width'],
                            sort_order=index,
                            text_align='left',
                        ))
            else:
                # 其他历史项目原本所有版本共用一套列配置，先保留给第一个版本，
                # 再为其余版本复制一份，确保后续设置互不影响。
                first_version = versions[0]
                for column in legacy:
                    column.version_id = first_version.id
                for version in versions[1:]:
                    for source in legacy:
                        db.session.add(CustomColumn(
                            project_id=project_id,
                            version_id=version.id,
                            name=source.name,
                            key=source.key,
                            is_system=source.is_system,
                            is_visible=source.is_visible,
                            width=source.width,
                            sort_order=source.sort_order,
                            text_align=source.text_align or 'left',
                        ))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning('version_columns 迁移提示: %s', exc)

def register_database_cli(app):
    """注册数据库初始化命令；迁移逻辑保持在核心层，避免启动入口膨胀。"""
    @app.cli.command('init-db')
    def init_db_command():
        create_database()
        initialize_auth_data()
        migrate_sort_order()
        current_app.logger.info('数据库初始化完成')
