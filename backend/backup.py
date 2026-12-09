"""MySQL 全量备份、回滚和定时任务领域。

备份目录统一由 ``config.BACKUP_DIR`` 指向项目下的 ``Data_Backup``。每个备份
是一个 ZIP 文件，内部同时保存：

* ``manifest.json``：时间、数据库名、表数量、数据行数和图片数量；
* ``database.json``：所有表的所有行，日期、Decimal 和图片 BLOB 会先编码成
  可逆的 JSON 类型；
* ``schema.sql``：当时的表结构，便于人工排查。

定时任务只执行 SHOW/SELECT 和文件写入，不修改业务数据库；回滚是唯一会写回
数据库的流程，并且接口会先创建 ``restore_safety`` 保护备份。清理逻辑只匹配
本程序生成的 ZIP，不会误删旧 SQL、其他文件或 MySQL 中的业务数据。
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
    BACKUP_FILE_PREFIX, BACKUP_FILE_SUFFIX,
    BACKUP_INTERVAL_SECONDS, BACKUP_RETENTION_SECONDS,
)

bp = Blueprint('backup', __name__)
_backup_scheduler_started = False
_backup_scheduler_lock = threading.Lock()

# 备份线程是 Flask 进程的守护线程：应用退出时不会阻止 Python 结束，
# 同时用进程内锁避免开发模式或重复导入时创建多个定时器。

def _backup_json_value(value):
    """将 MySQL 返回值转换成可逆的 JSON 值，尤其保留图片 BLOB。"""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {'__type__': 'bytes', 'value': base64.b64encode(bytes(value)).decode('ascii')}
    if isinstance(value, datetime):
        return {'__type__': 'datetime', 'value': value.isoformat(sep=' ')}
    if isinstance(value, date):
        return {'__type__': 'date', 'value': value.isoformat()}
    if isinstance(value, datetime_time):
        return {'__type__': 'time', 'value': value.isoformat()}
    if isinstance(value, Decimal):
        return {'__type__': 'decimal', 'value': str(value)}
    return value


def _restore_json_value(value):
    """恢复全量备份中的特殊值，保证日期、数字和图片可以重新写回 MySQL。"""
    if not isinstance(value, dict) or '__type__' not in value:
        return value
    value_type = value.get('__type__')
    raw = value.get('value')
    if value_type == 'bytes':
        return base64.b64decode(raw or '')
    if value_type == 'datetime':
        return datetime.fromisoformat(raw)
    if value_type == 'date':
        return date.fromisoformat(raw)
    if value_type == 'time':
        return datetime_time.fromisoformat(raw)
    if value_type == 'decimal':
        return Decimal(raw)
    raise ValueError(f'备份中存在未知数据类型：{value_type}')


def _quote_mysql_identifier(identifier):
    """安全引用备份中的表名/字段名；名称来自 SHOW TABLES/备份自身。"""
    return '`' + str(identifier).replace('`', '``') + '`'


def cleanup_old_backups(backup_dir=None):
    """只删除本程序生成且超过七天的 ZIP 备份，不触碰其他文件。"""
    backup_dir = backup_dir or config.BACKUP_DIR
    os.makedirs(backup_dir, exist_ok=True)
    deadline = time.time() - BACKUP_RETENTION_SECONDS
    deleted = 0
    for entry in os.scandir(backup_dir):
        if not entry.is_file() or not entry.name.startswith(BACKUP_FILE_PREFIX) or not entry.name.endswith(BACKUP_FILE_SUFFIX):
            continue
        try:
            if entry.stat().st_mtime < deadline:
                os.remove(entry.path)
                deleted += 1
        except OSError as exc:
            current_app.logger.warning('删除过期备份失败 %s：%s', entry.path, exc)
    if deleted:
        current_app.logger.info('已清理 %s 个七天前的数据库备份', deleted)
    return deleted


def create_full_database_backup(reason='scheduled'):
    """把当前数据库的所有表、所有字段和图片 BLOB 打包到一个 ZIP。

    该函数只执行 SELECT/SHOW 和文件写入，不执行 INSERT、UPDATE、DELETE，
    因此定时备份不会改变业务数据库。先写临时文件，完成后原子替换，避免
    页面看到半成品备份。
    """
    # 目录来自配置而不是写死在路由里。当前默认值是项目目录下的
    # Data_Backup，管理员页面、定时器和回滚都通过同一个配置入口读取。
    backup_dir = config.BACKUP_DIR
    os.makedirs(backup_dir, exist_ok=True)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f'{BACKUP_FILE_PREFIX}{timestamp}{BACKUP_FILE_SUFFIX}'
    collision_index = 1
    while os.path.exists(os.path.join(backup_dir, filename)):
        filename = f'{BACKUP_FILE_PREFIX}{timestamp}_{collision_index}{BACKUP_FILE_SUFFIX}'
        collision_index += 1
    filepath = os.path.join(backup_dir, filename)
    temp_path = filepath + '.tmp'
    schema_sql = []
    table_names = []
    row_count = 0
    image_count = 0
    created_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    # 这里不能再使用“rows = ...all()”或“payload = {'tables': ...}”：
    # 图片以 LONGBLOB 保存在 MySQL 中，全部读入后再 json.dumps 会同时保留
    # 原始 BLOB、Base64 字符串、序列化后的大字符串和 ZIP 压缩缓冲，
    # 很容易在 16GB 内存机器上触发 MemoryError。
    #
    # 新实现每次只保留一条数据库记录，直接把 JSON 字节写入 ZIP。备份文件
    # 的 database.json 仍是原来的 JSON 结构（tables + manifest），所以旧的
    # 管理页面和回滚逻辑不需要改格式；只是对象不再一次性驻留内存。
    try:
        # 使用独立连接读取全库，避免 ORM 关系序列化时遗漏图片或自定义列。
        with db.engine.connect() as conn:
            table_rows = conn.exec_driver_sql('SHOW TABLES').fetchall()
            table_names = [row[0] for row in table_rows]

            # 先打开临时 ZIP，再流式写 database.json。ZipFile 的写入对象只
            # 接收 bytes，因此每条记录序列化完成后立即释放临时字符串和 BLOB。
            with ZipFile(temp_path, 'w', compression=ZIP_DEFLATED, compresslevel=6) as archive:
                with archive.open('database.json', 'w') as database_stream:
                    database_stream.write(b'{"tables":{')
                    for table_index, table_name in enumerate(table_names):
                        quoted_table = _quote_mysql_identifier(table_name)
                        if table_index:
                            database_stream.write(b',')
                        database_stream.write(
                            json.dumps(table_name, ensure_ascii=False).encode('utf-8')
                        )
                        database_stream.write(b':[')

                        create_row = conn.exec_driver_sql(
                            f'SHOW CREATE TABLE {quoted_table}'
                        ).first()
                        if create_row is not None and len(create_row) > 1:
                            schema_sql.append(str(create_row[1]).rstrip(';') + ';')

                        # stream_results=True 让 PyMySQL 尽量使用服务端游标，
                        # 避免驱动先把整张表（尤其图片表）加载到客户端内存。
                        result = conn.execution_options(stream_results=True).exec_driver_sql(
                            f'SELECT * FROM {quoted_table}'
                        ).mappings()
                        first_row = True
                        try:
                            for row in result:
                                if not first_row:
                                    database_stream.write(b',')
                                first_row = False
                                serialized = {
                                    key: _backup_json_value(value)
                                    for key, value in row.items()
                                }
                                database_stream.write(
                                    json.dumps(
                                        serialized,
                                        ensure_ascii=False,
                                        separators=(',', ':'),
                                    ).encode('utf-8')
                                )
                                row_count += 1
                                if (
                                    table_name in {'case_images', 'requirement_images'}
                                    and row.get('image_data')
                                ):
                                    image_count += 1
                        finally:
                            # 显式关闭服务端游标，确保下一张表的 SHOW/SELECT
                            # 不会因为上一张表仍占用 MySQL 连接而失败。
                            result.close()
                        database_stream.write(b']')

                    manifest = {
                        'format': 'case-manager-full-backup',
                        'format_version': 1,
                        'created_at': created_at,
                        'reason': reason,
                        'database': config.DB_NAME,
                        'table_count': len(table_names),
                        'row_count': row_count,
                        'image_count': image_count,
                    }
                    # manifest 放在 database.json 的后面仍然是合法 JSON，
                    # json.loads 不依赖字段顺序；单独的 manifest.json 也会
                    # 继续写入，管理页面优先读取它来快速展示备份信息。
                    database_stream.write(b'},"manifest":')
                    database_stream.write(
                        json.dumps(
                            manifest,
                            ensure_ascii=False,
                            separators=(',', ':'),
                        ).encode('utf-8')
                    )
                    database_stream.write(b'}')

                archive.writestr(
                    'manifest.json',
                    json.dumps(manifest, ensure_ascii=False, indent=2),
                )
                archive.writestr('schema.sql', '\n\n'.join(schema_sql) + '\n')
    except Exception:
        # 只要数据库读取、JSON 序列化或压缩任一步失败，都不留下 .tmp，
        # 避免下一次启动或管理页面把半成品误认为正式备份。
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise
    # 临时 ZIP 完整关闭后再原子替换，管理页面永远只会看到完整文件。
    os.replace(temp_path, filepath)
    current_app.logger.info(
        '数据库全量备份完成：%s，表 %s 个，数据行 %s 行，图片 %s 张，原因：%s',
        filepath, len(table_names), row_count, image_count, reason,
    )
    return filepath, manifest


def list_full_database_backups():
    """读取备份清单供管理页面展示，损坏文件也明确标记而不直接隐藏。"""
    os.makedirs(config.BACKUP_DIR, exist_ok=True)
    result = []
    for entry in os.scandir(config.BACKUP_DIR):
        if not entry.is_file() or not entry.name.startswith(BACKUP_FILE_PREFIX) or not entry.name.endswith(BACKUP_FILE_SUFFIX):
            continue
        item = {
            'filename': entry.name,
            'size': entry.stat().st_size,
            'created_at': datetime.fromtimestamp(entry.stat().st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
            'valid': False,
        }
        try:
            with ZipFile(entry.path, 'r') as archive:
                manifest = json.loads(archive.read('manifest.json').decode('utf-8'))
            item.update({
                'created_at': manifest.get('created_at') or item['created_at'],
                'reason': manifest.get('reason', 'scheduled'),
                'table_count': manifest.get('table_count', 0),
                'row_count': manifest.get('row_count', 0),
                'image_count': manifest.get('image_count', 0),
                'valid': manifest.get('format') == 'case-manager-full-backup',
            })
        except Exception as exc:
            item['error'] = str(exc)
        result.append(item)
    result.sort(key=lambda item: item.get('created_at', ''), reverse=True)
    return result


def _resolve_backup_path(filename):
    """限制回滚目标只能是 Data_Backup 下本程序生成的 ZIP 文件。"""
    if not filename or secure_filename(filename) != filename:
        raise ValueError('备份文件名不合法')
    if not filename.startswith(BACKUP_FILE_PREFIX) or not filename.endswith(BACKUP_FILE_SUFFIX):
        raise ValueError('只能回滚系统生成的全量备份')
    backup_dir = os.path.realpath(config.BACKUP_DIR)
    path = os.path.realpath(os.path.join(backup_dir, filename))
    if os.path.commonpath([backup_dir, path]) != backup_dir or not os.path.isfile(path):
        raise FileNotFoundError('备份文件不存在')
    return path


def restore_full_database_backup(filepath):
    """恢复全量备份；恢复前由接口自动生成当前数据的保护性备份。"""
    with ZipFile(filepath, 'r') as archive:
        manifest = json.loads(archive.read('manifest.json').decode('utf-8'))
        if manifest.get('format') != 'case-manager-full-backup' or manifest.get('format_version') != 1:
            raise ValueError('不支持的备份格式')
        payload = json.loads(archive.read('database.json').decode('utf-8'))
    backup_tables = payload.get('tables') or {}
    if not backup_tables:
        raise ValueError('备份中没有数据库表数据')

    with db.engine.begin() as conn:
        current_tables = [row[0] for row in conn.exec_driver_sql('SHOW TABLES').fetchall()]
        unknown_tables = set(backup_tables) - set(current_tables)
        if unknown_tables:
            raise ValueError('当前数据库缺少备份中的表：' + '、'.join(sorted(unknown_tables)))
        conn.exec_driver_sql('SET FOREIGN_KEY_CHECKS=0')
        try:
            # 使用 DELETE 而不是 TRUNCATE，尽量让同一事务可以回滚；备份保留
            # 自增主键原值，恢复后图片引用和用例关系不会改变。
            for table_name in current_tables:
                conn.exec_driver_sql(f'DELETE FROM {_quote_mysql_identifier(table_name)}')
            for table_name, rows in backup_tables.items():
                if not rows:
                    continue
                columns = list(rows[0].keys())
                quoted_columns = ','.join(_quote_mysql_identifier(column) for column in columns)
                bind_names = ','.join(f':v{index}' for index in range(len(columns)))
                statement = text(
                    f'INSERT INTO {_quote_mysql_identifier(table_name)} ({quoted_columns}) VALUES ({bind_names})'
                )
                values = [
                    {f'v{index}': _restore_json_value(row.get(column)) for index, column in enumerate(columns)}
                    for row in rows
                ]
                conn.execute(statement, values)
        finally:
            conn.exec_driver_sql('SET FOREIGN_KEY_CHECKS=1')
    db.session.remove()
    current_app.logger.warning('已从全量备份恢复数据库：%s', filepath)
    return manifest


@bp.route('/api/admin/backups', methods=['GET'])
def list_backups():
    cleanup_old_backups()
    return jsonify({'success': True, 'data': list_full_database_backups()})


@bp.route('/api/admin/backups/<string:filename>/restore', methods=['POST'])
def restore_backup(filename):
    data = request.get_json(silent=True) or {}
    if data.get('password') != config.DELETE_PASSWORD:
        return jsonify({'success': False, 'message': '密码错误，无法回滚备份'}), 403
    try:
        source_path = _resolve_backup_path(filename)
        current_path, current_manifest = create_full_database_backup(reason='restore_safety')
        restore_manifest = restore_full_database_backup(source_path)
        return jsonify({
            'success': True,
            'data': {
                'restored': restore_manifest,
                'safety_backup': os.path.basename(current_path),
                'safety_backup_created_at': current_manifest.get('created_at'),
            },
        })
    except (BadZipFile, KeyError, ValueError, FileNotFoundError) as exc:
        current_app.logger.exception('回滚备份失败')
        return jsonify({'success': False, 'message': f'回滚失败：{exc}'}), 400
    except Exception as exc:
        current_app.logger.exception('回滚备份发生未预期错误')
        return jsonify({'success': False, 'message': f'回滚失败：{exc}'}), 500


def _backup_scheduler_loop(application):
    """后台定时线程：每 12 小时备份一次，并清理七天前的备份。"""
    while True:
        # 需求是“启动后每 12 小时一次”，因此不在启动瞬间额外执行备份，
        # 避免多个 Flask 工作进程启动时同时对 MySQL 做全量读取。
        time.sleep(BACKUP_INTERVAL_SECONDS)
        try:
            with application.app_context():
                cleanup_old_backups()
                create_full_database_backup(reason='scheduled')
        except Exception:
            application.logger.exception('定时全量备份失败')


def start_backup_scheduler(application):
    """启动单例守护线程，避免 Flask 调试重载重复创建定时器。"""
    global _backup_scheduler_started
    with _backup_scheduler_lock:
        if _backup_scheduler_started:
            return
        _backup_scheduler_started = True
        # daemon=True 保证关闭 Flask 时线程随进程退出，不会留下独立后台进程。
        scheduler = threading.Thread(
            target=_backup_scheduler_loop,
            args=(application,),
            name='case-manager-backup-scheduler',
            daemon=True,
        )
        scheduler.start()
        application.logger.info('定时全量备份已启动：间隔 12 小时，保留 7 天，目录：%s', config.BACKUP_DIR)


# ------------------- 初始化 -------------------
