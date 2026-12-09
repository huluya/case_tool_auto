"""后端共享基础能力。

本文件不承载具体的项目或用例业务，而是提供所有蓝图都会使用的底层能力：

1. 统一日志：同时输出到控制台和 ``logs/case_manager.log``，方便 PyCharm
   运行时查看，也方便服务异常后追查；
2. 数据库和账号初始化：兼容已有 MySQL 数据库，启动时只补缺失结构和数据；
3. 登录态与权限：权限来自数据库角色表，路由通过当前用户和数据范围判断；
4. 版本级列配置：确保同一项目的不同版本不会互相覆盖列顺序、显示状态和宽度。

业务路由模块只调用这里的公共函数，不直接复制登录、数据范围和初始化逻辑，
这样后续增加 AI 用例生成或 AI 总结时，可以复用同一套权限和数据库上下文。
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
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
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

def configure_logging(app):
    """同时把应用日志输出到控制台和本地文件。

    PyCharm 对 Flask/Werkzeug 默认的 stderr 日志处理不稳定，尤其是
    ``debug=True`` 开启重载进程时，访问日志容易看不到。这里为 Flask 和
    Werkzeug 使用同一组处理器：控制台使用 stdout，文件使用按大小轮转的
    ``logs/case_manager.log``，避免长期运行时日志文件无限增长。
    """
    log_dir = os.path.join(config.BASE_DIR, 'logs')
    os.makedirs(log_dir, exist_ok=True)
    formatter = logging.Formatter(
        '%(asctime)s [%(levelname)s] %(name)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    console_handler._case_manager_console = True

    file_handler = RotatingFileHandler(
        os.path.join(log_dir, 'case_manager.log'),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding='utf-8',
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)
    file_handler._case_manager_file = True

    # Flask 默认处理器会把日志写到 stderr；移除它，统一交给 stdout 和文件。
    if default_handler in app.logger.handlers:
        app.logger.removeHandler(default_handler)

    for logger in (app.logger, logging.getLogger('werkzeug')):
        logger.setLevel(logging.INFO)
        logger.propagate = False
        if not any(getattr(h, '_case_manager_console', False) for h in logger.handlers):
            logger.addHandler(console_handler)
        if not any(getattr(h, '_case_manager_file', False) for h in logger.handlers):
            logger.addHandler(file_handler)



ROLE_READONLY = 0
ROLE_TEST = 1
ROLE_ADMIN = 2
ROLE_DEMO = 3
# 权限定义集中在后端，角色实际勾选结果写入 roles.permissions。
# 前端通过 /api/admin/permission-definitions 读取这些文字，不按账号名判断业务权限。
PERMISSION_DEFINITIONS = {
    'view_data': '查看项目、版本和用例',
    'export_data': '导出用例和执行总结',
    'edit_cases': '编辑用例、执行结果和图片',
    'create_project': '新增项目',
    'edit_project': '编辑项目',
    'delete_project': '删除项目',
    'create_version': '新增版本',
    'edit_version': '编辑版本',
    'delete_version': '删除版本',
    'copy_version': '复制版本或项目',
    'import_cases': '导入用例',
    'delete_cases': '删除用例',
    'manage_columns': '管理列设置',
    'manage_merges': '合并和取消合并单元格',
    'manage_requirements': '管理需求记录',
    'reorder_projects_versions': '调整项目和版本顺序',
    'view_backup': '查看数据库备份',
    'restore_backup': '回滚数据库备份',
}

ROLE_PERMISSION_DEFAULTS = {
    ROLE_READONLY: {'view_data', 'export_data'},
    ROLE_TEST: {
        'view_data', 'export_data', 'edit_cases', 'import_cases', 'delete_cases',
        'manage_columns', 'manage_merges', 'manage_requirements',
        'reorder_projects_versions',
    },
    ROLE_ADMIN: set(PERMISSION_DEFINITIONS),
    ROLE_DEMO: set(PERMISSION_DEFINITIONS) - {'view_backup', 'restore_backup'},
}

# 兼容旧版本路由名称的权限映射。只有写请求才按这里拦截，所有具体权限仍
# 通过角色表的 permissions 字段读取。
ENDPOINT_PERMISSIONS = {
    'create_project': 'create_project', 'update_project': 'edit_project',
    'delete_project': 'delete_project', 'update_project_order': 'reorder_projects_versions',
    'create_version': 'create_version', 'update_version': 'edit_version',
    'delete_version': 'delete_version', 'copy_version': 'copy_version',
    'update_version_order': 'reorder_projects_versions',
    'update_version_sticky_header': 'manage_columns',
    'create_requirement': 'manage_requirements', 'update_requirement': 'manage_requirements',
    'delete_requirement': 'manage_requirements', 'upload_requirement_images': 'manage_requirements',
    'delete_requirement_image': 'manage_requirements', 'upload_requirement_files': 'manage_requirements',
    'delete_requirement_file': 'manage_requirements',
    'add_column': 'manage_columns', 'update_column': 'manage_columns',
    'delete_column': 'manage_columns', 'update_columns_order': 'manage_columns',
    'create_merge': 'manage_merges', 'delete_merge': 'manage_merges',
    'merge_same_modules': 'manage_merges',
    'import_cases': 'import_cases', 'create_case': 'edit_cases',
    'create_cases_batch': 'edit_cases', 'update_case': 'edit_cases',
    'delete_case': 'delete_cases', 'delete_cases_batch': 'delete_cases',
    'clipboard_cases': 'edit_cases', 'reset_case_numbers': 'edit_cases',
    'reset_case_status': 'edit_cases', 'clear_case_column': 'edit_cases',
    'upload_image': 'edit_cases', 'delete_image': 'edit_cases',
    'create_summary_section': 'edit_cases', 'update_summary_section': 'edit_cases',
    'delete_summary_section': 'edit_cases', 'upload_summary_section_images': 'edit_cases',
    'delete_summary_image': 'edit_cases',
    'list_backups': 'view_backup', 'restore_backup': 'restore_backup',
}
BACKUP_FILE_PREFIX = 'case_manager_backup_'
BACKUP_FILE_SUFFIX = '.zip'
BACKUP_INTERVAL_SECONDS = 12 * 60 * 60
BACKUP_RETENTION_SECONDS = 7 * 24 * 60 * 60


def normalize_row_height(value, default=36):
    """统一校验前端传入的行高，避免异常值破坏表格布局。"""
    try:
        return max(24, min(360, int(value or default)))
    except (TypeError, ValueError):
        return default


def migrate_auth_schema():
    """为已有权限、账号和项目表补充数据库维护字段。"""
    with db.engine.begin() as conn:
        for table, column, definition in (
            ('roles', 'can_write', 'TINYINT(1) NULL DEFAULT NULL'),
            ('roles', 'can_manage', 'TINYINT(1) NULL DEFAULT NULL'),
            ('roles', 'permissions', "TEXT NOT NULL"),
            ('users', 'data_scope', "VARCHAR(100) NOT NULL DEFAULT 'shared'"),
            ('users', 'is_super_admin', 'TINYINT(1) NOT NULL DEFAULT 0'),
            ('users', 'token_version', 'INT NOT NULL DEFAULT 0'),
            ('projects', 'sort_order', 'INT NOT NULL DEFAULT 0'),
            ('projects', 'data_scope', "VARCHAR(100) NOT NULL DEFAULT 'shared'"),
            ('versions', 'sticky_header', 'TINYINT(1) NOT NULL DEFAULT 0'),
        ):
            try:
                conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {column} {definition}'))
            except Exception:
                pass  # 字段已存在
        conn.execute(text("UPDATE users SET data_scope = 'shared' WHERE data_scope IS NULL OR data_scope = ''"))
        conn.execute(text("UPDATE projects SET data_scope = 'shared' WHERE data_scope IS NULL OR data_scope = ''"))
        conn.execute(text("UPDATE roles SET permissions = '{}' WHERE permissions IS NULL OR permissions = ''"))
        # 旧数据库中 admin 账号就是系统超级管理员，迁移只标记它，不改变其他账号。
        conn.execute(text("UPDATE users SET is_super_admin = 1 WHERE username = 'admin'"))


def initialize_auth_data():
    """创建权限表并补齐首次运行所需的角色和账号。"""
    try:
        db.create_all()
    except Exception:
        # 支持直接使用 flask run 的场景：数据库尚未创建时先创建库，
        # 再创建 roles/users 等应用表。
        create_database()
        db.create_all()
    migrate_auth_schema()
    role_seeds = (
        (ROLE_READONLY, '只读', '只能查看和导出数据', False, False),
        (ROLE_TEST, '测试', '可以编辑用例和执行结果', True, False),
        (ROLE_ADMIN, '管理员', '可以管理项目、版本、用例和数据恢复', True, True),
        (ROLE_DEMO, '展示', '可以完整操作独立展示数据', True, True),
    )
    roles = {}
    for status, name, description, can_write, can_manage in role_seeds:
        role = Role.query.filter_by(status=status).first()
        if not role:
            role = Role(
                status=status, name=name, description=description,
                can_write=can_write, can_manage=can_manage,
                permissions=json.dumps({key: True for key in ROLE_PERMISSION_DEFAULTS[status]}, ensure_ascii=False),
                is_active=True
            )
            db.session.add(role)
            db.session.flush()
        else:
            # 旧版本角色表没有权限字段时，迁移出的 NULL 才使用默认值；
            # 后续管理员在数据库中的修改不会被启动流程覆盖。
            if role.can_write is None:
                role.can_write = can_write
            if role.can_manage is None:
                role.can_manage = can_manage
            # 老库新增 TEXT 字段后，MySQL 可能把已有行填成空字符串，也可能
            # 由模型默认值表现为 {}；两者都代表“尚未迁移”，不能当成已配置的
            # 零权限，否则 test/luya 会突然失去原有编辑能力。
            if not role.permissions or str(role.permissions).strip() in {'{}', '[]', 'null'}:
                role.permissions = json.dumps(
                    {key: True for key in ROLE_PERMISSION_DEFAULTS[status]},
                    ensure_ascii=False,
                )
        roles[status] = role

    user_seeds = (
        ('admin', '123456', ROLE_ADMIN, 'shared'),
        ('test', '123456', ROLE_TEST, 'shared'),
        ('readonly', '123456', ROLE_READONLY, 'shared'),
        # luya 是独立的展示/演示账号：拥有完整操作权限，可编辑自己的演示数据，
        # 但通过 data_scope 与正式账号的数据完全隔离。
        ('luya', '123456', ROLE_DEMO, 'luya_demo'),
    )
    for username, password, role_status, data_scope in user_seeds:
        user = User.query.filter_by(username=username).first()
        if not user:
            db.session.add(User(
                username=username,
                password_hash=generate_password_hash(password),
                role_id=roles[role_status].id,
                data_scope=data_scope,
                is_super_admin=username == 'admin',
                is_active=True,
            ))
        elif username == 'admin':
            user.is_super_admin = True
        elif username == 'luya':
            # luya 的数据范围必须保持独立，但角色一旦在设置页被管理员调整，
            # 后续启动不再强行改回“展示”角色，真正的能力由角色 permissions 决定。
            user.data_scope = data_scope
        elif not user.role_id:
            user.role_id = roles[role_status].id
    db.session.commit()
    luya = User.query.filter_by(username='luya', is_active=True).first()
    if luya and luya.data_scope != 'luya_demo':
        luya.data_scope = 'luya_demo'
        db.session.commit()
    initialize_luya_demo_data()


def initialize_luya_demo_data():
    """为 luya 创建文档系统式的两组可操作示例内容。

    示例按项目拆分，软件项目讲骑行卡和优惠券，硬件项目讲轨迹、CAN
    模拟和手表。初始化是幂等的：项目或版本被删除后会重新创建；已有
    用例则不覆盖，避免用户在展示账号中补充的内容被启动流程覆盖。
    """
    luya = User.query.filter_by(username='luya', is_active=True).first()
    if not luya:
        return
    scope = luya.data_scope or 'luya_demo'
    demo_projects = [
        {
            'name': '软件功能示例',
            'description': '以骑行卡、优惠券和订单为例，边写边介绍软件用例的编写与验证方式。',
            'version': '骑行卡与优惠券',
            'column_name': '示例说明',
            'column_key': 'demo_note',
            'cases': [
                ('账号与会员', '登录后查看骑行卡权益', '用户已注册并完成登录，账号处于正常状态。', '打开会员中心，进入骑行卡页面，查看当前卡类型、剩余次数和有效期。', '页面展示的信息与后台会员权益一致；未登录用户被引导登录。', '先看前置条件，再按操作步骤逐项验证，最后核对权益数据。', 'P0', '适合演示标题、前置条件、步骤和预期结果如何对应。'),
                ('骑行卡', '购买月卡并展示权益', '用户已登录，账户余额或支付方式可用，当前没有生效中的同类月卡。', '选择月卡，确认价格和权益，完成支付后返回会员中心。', '支付成功后月卡立即生效，显示有效期、可用次数和使用规则；支付失败不扣除权益。', 'P0', '一条用例只描述一个主流程，支付成功和失败可拆成两条用例。'),
                ('骑行卡', '月卡到期后不可继续抵扣', '账号存在一张已过期的月卡，仍有历史剩余次数。', '进入骑行下单页，选择车辆并提交订单，观察费用计算。', '过期月卡不再抵扣车费，页面提示月卡已过期，并引导购买新的骑行卡。', 'P1', '通过边界日期准备数据，验证页面展示、费用计算和提示文案。'),
                ('优惠券', '领取新人优惠券', '新用户已完成注册，活动在有效期内且账号未领取过新人券。', '进入优惠券中心，点击新人优惠券的领取按钮，再刷新页面查看卡券列表。', '领取成功后优惠券出现在“未使用”列表，券面显示门槛、面额和有效期。', 'P1', '刷新后仍能看到数据，说明前端展示和后端保存都正常。'),
                ('优惠券', '骑行下单自动使用可用优惠券', '账号有一张未过期且满足门槛的骑行优惠券。', '创建满足使用门槛的骑行订单，进入费用确认页，查看优惠券选择和实付金额。', '系统默认选择符合条件的优惠券，优惠金额和实付金额计算准确，订单明细可追溯。', 'P0', '重点检查金额计算、优惠券状态和订单明细三个结果。'),
                ('优惠券', '订单取消后优惠券恢复可用', '账号有一张可用优惠券，骑行订单已创建但尚未开始。', '使用优惠券创建订单，随后取消订单，再返回优惠券中心查看状态。', '订单取消后优惠券恢复为“未使用”；重复取消不会产生多张优惠券。', 'P1', '这是典型的状态回退场景，适合演示执行结果切换和问题记录。'),
                ('优惠券', '过期优惠券不可使用', '账号有一张超过有效期的优惠券，券面状态为“已过期”。', '创建骑行订单，在费用确认页打开优惠券列表并尝试选择过期券。', '过期券不可选择，页面明确显示过期原因，实付金额不被错误减免。', 'P1', '同时验证列表状态、交互禁用和最终金额，避免只测到其中一层。'),
                ('订单与退款', '购买骑行卡退款后权益回收', '用户已成功购买骑行卡，订单处于可退款状态。', '提交退款申请，完成退款，再回到会员中心和订单详情查看状态。', '退款成功后订单状态正确，未使用权益被回收，退款金额与订单记录一致。', 'P2', '退款属于异步流程，建议补充处理中、成功、失败三种结果。'),
                ('平台使用', '勾选用例后双击打开完整编辑', '当前版本已经显示用例列表，编辑模式已打开。', '勾选一条用例，再双击该用例的标题、备注或其他任意列。', '打开完整编辑窗口，可以同时编辑当前用例显示的全部列；保存后列表内容同步更新。', 'P1', '展示账号可用这个动作快速修改一条完整用例，不需要逐列编辑。'),
                ('平台使用', '未勾选用例时单击编辑当前单元格', '当前版本已经显示用例列表，编辑模式已打开，且未勾选用例。', '单击任意单元格直接输入；需要大段内容时双击该单元格打开大文本编辑窗口。', '单击只编辑当前行当前列，双击打开当前字段的大文本编辑，不会误打开整行编辑。', 'P1', '这是列表快速编辑方式：选中用例和不选中用例的双击行为不同。'),
                ('平台使用', '在版本上复制到其他项目', '当前账号有两个项目，编辑模式已打开，源版本中已有完整用例。', '右键版本名称，选择“复制到其他项目”，选择目标项目并输入目标版本名称后确认。', '目标项目新增一份完整版本，包含列配置、用例、执行结果、图片、合并关系和需求记录；源项目保持不变。', 'P1', '跨项目复制针对整个版本，不在用例行上操作，也不会改变源项目的版本排序。'),
            ],
        },
        {
            'name': '硬件测试示例',
            'description': '以轨迹、CAN 模拟和手表互联为例，展示软硬件联调类用例的写法。',
            'version': '轨迹、CAN模拟与手表',
            'column_name': '示例说明',
            'column_key': 'demo_note',
            'cases': [
                ('轨迹', '骑行过程中轨迹连续记录', '手机定位权限已开启，车辆和账号已绑定，网络连接正常。', '开始骑行，连续行驶一段距离后暂停，再结束骑行并打开轨迹详情。', '轨迹点按时间顺序连续记录，起终点、距离和骑行时间与实际情况基本一致。', 'P0', '轨迹类用例要同时关注地图线、里程、时间和数据落库。'),
                ('轨迹', 'GPS 弱信号时轨迹自动补点', '进入高楼、隧道等 GPS 信号较弱区域，骑行记录正在进行。', '观察信号变弱、恢复和结束骑行三个阶段的轨迹表现。', '弱信号期间不产生明显异常跳点，信号恢复后轨迹继续记录，最终距离计算合理。', 'P1', '可将实际路线截图粘贴到备注中，作为问题复现的现场依据。'),
                ('轨迹', '暂停后恢复骑行轨迹不丢失', '骑行已开始并产生轨迹点，设备电量充足。', '点击暂停，等待一段时间后点击继续，结束骑行并查看轨迹。', '暂停期间不累计骑行距离，恢复后继续使用同一条记录，前后轨迹连接正常。', 'P1', '重点检查暂停状态、时间统计和轨迹连接处是否出现断线。'),
                ('CAN模拟', '模拟车速报文并同步仪表', 'CAN 模拟器已连接，报文周期和信号定义配置正确。', '依次发送 0、10、30、60 km/h 车速报文，观察仪表和平台显示。', '仪表车速按报文实时变化，单位和小数处理正确，停止发送后状态符合设计。', 'P0', '这是 CAN 模拟的基础示例，可在备注中记录报文 ID、周期和信号值。'),
                ('CAN模拟', '模拟电池电量变化', 'CAN 模拟器已加载电池 SOC 报文，车辆处于上电状态。', '发送 100%、50%、20% 和 0% 的 SOC 数据，观察仪表电量显示和告警。', '电量显示与输入值一致，低电量和亏电告警在阈值处正确触发与恢复。', 'P0', '边界值要单独记录，避免只验证中间值而漏掉阈值问题。'),
                ('CAN模拟', '异常报文和报文中断处理', '车辆已上电，平台正在接收 CAN 报文。', '发送错误格式、超时以及停止发送报文，观察仪表、日志和告警。', '系统不崩溃，异常被记录并给出明确提示；报文恢复后状态能够恢复。', 'P1', '异常类用例的预期结果应包含保护、记录和恢复三个部分。'),
                ('手表', '手表首次绑定并同步账号', '手表已充电并进入蓝牙可发现状态，手机已登录目标账号。', '打开设备管理，搜索手表并完成绑定，检查手表端和手机端账号信息。', '绑定成功后设备列表显示手表，双方账号一致，重复绑定有明确提示。', 'P0', '适合演示硬件连接类用例的前置条件和双端验证方式。'),
                ('手表', '手表显示骑行状态和速度', '手表已绑定，车辆已开始骑行，车机或手机能够提供速度数据。', '开始骑行并改变速度，观察手表端骑行状态、速度和累计时间。', '手表状态及时从待机切换到骑行，速度和时间刷新正常，单位显示一致。', 'P1', '记录手机、车辆和手表三端的观察结果，便于定位同步链路问题。'),
                ('手表', '蓝牙断开后重新连接并恢复数据', '手表已经绑定并正在同步骑行数据。', '关闭手机蓝牙或离开有效范围，等待断开提示后重新开启蓝牙并回到有效范围。', '断开状态有明确提示；重新连接后设备恢复在线，未同步的数据能够补传且不重复。', 'P1', '这是典型的断连恢复场景，建议配合日志和时间点一起记录。'),
            ],
        },
    ]

    for project_def in demo_projects:
        project_name = project_def['name']
        project = Project.query.filter_by(name=project_name, data_scope=scope).first()
        if not project:
            # 项目名称是全局唯一的；若正式数据中占用了示例名称，不覆盖正式项目。
            name_conflict = Project.query.filter_by(name=project_name).first()
            if name_conflict:
                current_app.logger.warning('luya 示例项目名称已被其他数据范围占用：%s', project_name)
                continue
            max_order = db.session.query(db.func.max(Project.sort_order)).filter_by(
                data_scope=scope
            ).scalar()
            project = Project(
                name=project_name,
                description=project_def['description'],
                sort_order=(max_order if max_order is not None else -1) + 1,
                data_scope=scope,
            )
            db.session.add(project)
            db.session.flush()

        version = Version.query.filter_by(
            project_id=project.id, version_name=project_def['version']
        ).first()
        if not version:
            version = Version(
                project_id=project.id,
                version_name=project_def['version'],
                sort_order=0,
            )
            db.session.add(version)
            db.session.flush()
        init_system_columns(project.id, version.id)

        custom_column = CustomColumn.query.filter_by(
            project_id=project.id,
            version_id=version.id,
            key=project_def['column_key'],
        ).first()
        if not custom_column:
            max_column_order = db.session.query(db.func.max(CustomColumn.sort_order)).filter_by(
                project_id=project.id, version_id=version.id
            ).scalar()
            custom_column = CustomColumn(
                project_id=project.id,
                version_id=version.id,
                name=project_def['column_name'],
                key=project_def['column_key'],
                is_system=False,
                is_visible=True,
                width=220,
                sort_order=(max_column_order if max_column_order is not None else -1) + 1,
            )
            db.session.add(custom_column)
            db.session.commit()

        existing_cases = TestCase.query.filter_by(
            project_id=project.id, version_id=version.id
        ).all()
        existing_titles = {case.title for case in existing_cases}
        next_case_no = len(existing_cases) + 1
        max_case_order = max((case.sort_order or 0 for case in existing_cases), default=0)
        added_count = 0
        for index, case_data in enumerate(project_def['cases'], start=1):
            # 新增示例时允许只填写“优先级 + 示例说明”；此时把示例说明
            # 同步放入备注，登录后可以直接看到边写边讲的内容。
            if len(case_data) == 7:
                module, title, precondition, steps, expected, priority, demo_note = case_data
                remark = demo_note
            else:
                module, title, precondition, steps, expected, remark, priority, demo_note = case_data
            if title in existing_titles:
                continue
            added_count += 1
            case = TestCase(
                project_id=project.id,
                version_id=version.id,
                case_no=str(next_case_no),
                module=module,
                title=title,
                precondition=precondition,
                steps=steps,
                expected_result=expected,
                priority=priority,
                status='未执行',
                remark=remark,
                sort_order=max_case_order + added_count * 1000,
            )
            case.set_custom_fields({project_def['column_key']: demo_note})
            db.session.add(case)
            next_case_no += 1
        if added_count:
            db.session.commit()


def auth_token_serializer():
    """返回带独立盐值的 token 签名器。"""
    return URLSafeTimedSerializer(config.SECRET_KEY, salt=config.AUTH_TOKEN_SALT)


def create_auth_token(user):
    """生成只包含账号 ID 和随机数的短 token，密码不会进入 token。"""
    return auth_token_serializer().dumps({
        'user_id': int(user.id),
        'token_version': int(user.token_version or 0),
        'nonce': os.urandom(16).hex(),
    })


def _user_from_token():
    """从 Authorization Bearer token 恢复登录账号，过期或伪造则返回 None。"""
    authorization = request.headers.get('Authorization', '')
    if not authorization.lower().startswith('bearer '):
        return None
    token = authorization[7:].strip()
    if not token:
        return None
    try:
        payload = auth_token_serializer().loads(token, max_age=config.AUTH_TOKEN_MAX_AGE)
        user_id = int(payload.get('user_id'))
    except (BadSignature, SignatureExpired, TypeError, ValueError, AttributeError):
        return None
    user = User.query.join(Role).filter(
        User.id == user_id,
        User.is_active.is_(True),
        Role.is_active.is_(True),
    ).first()
    if not user or int(payload.get('token_version', 0)) != int(user.token_version or 0):
        return None
    return user


def role_permission_set(role):
    """将数据库中的权限 JSON 统一解析为 set；坏数据不会导致接口 500。"""
    if not role:
        return set()
    try:
        value = json.loads(role.permissions or '{}')
        if isinstance(value, dict):
            return {key for key, enabled in value.items()
                    if key in PERMISSION_DEFINITIONS and bool(enabled)}
        if isinstance(value, list):
            return {key for key in value if key in PERMISSION_DEFINITIONS}
    except (TypeError, ValueError):
        pass
    # 仅作为历史数据库的过渡兼容；initialize_auth_data 会把默认值补回数据库。
    if role.can_manage:
        return set(PERMISSION_DEFINITIONS)
    if role.can_write:
        return set(ROLE_PERMISSION_DEFAULTS[ROLE_TEST])
    return set(ROLE_PERMISSION_DEFAULTS[ROLE_READONLY])


def user_has_permission(user, permission):
    """判断账号是否拥有某项权限；超级管理员拥有所有权限。"""
    return bool(user and (user.is_super_admin or permission in role_permission_set(user.role)))


def is_super_admin_user(user):
    """设置和全库备份只认数据库中标记的 admin 账号。"""
    return bool(user and user.is_super_admin and user.username == 'admin')


def current_user():
    """返回当前会话账号；优先读取 session，没有 session 时读取 Bearer token。"""
    # 若请求明确携带 Bearer token，以 token 为准，避免同一浏览器残留的
    # session cookie 覆盖接口调用方身份。
    if request.headers.get('Authorization', '').lower().startswith('bearer '):
        return _user_from_token()
    user_id = session.get('user_id')
    if user_id:
        user = User.query.join(Role).filter(
            User.id == user_id,
            User.is_active.is_(True),
            Role.is_active.is_(True),
        ).first()
        if user:
            return user
    return _user_from_token()


def current_data_scope(user=None):
    user = user or current_user()
    return (user.data_scope if user and user.data_scope else 'shared')


def project_is_accessible(project, user=None):
    return bool(project and project.data_scope == current_data_scope(user))


def request_is_outside_data_scope(user):
    """拦截通过猜 ID 访问其他账号数据的请求，保证隔离不只依赖前端列表。"""
    scope = current_data_scope(user)
    args = request.view_args or {}
    project_ids = []
    version_ids = []
    case_ids = []
    for key in ('project_id', 'source_project_id', 'target_project_id'):
        if args.get(key) is not None:
            project_ids.append(args[key])
    for key in ('version_id', 'source_version_id', 'target_version_id'):
        if args.get(key) is not None:
            version_ids.append(args[key])
    if args.get('case_id') is not None:
        case_ids.append(args['case_id'])
    if args.get('image_id') is not None:
        if (request.endpoint or '').rsplit('.', 1)[-1] in {'get_requirement_image_content', 'delete_requirement_image'}:
            image = db.session.get(RequirementImage, args['image_id'])
            if image and not project_is_accessible(image.requirement.version.project, user):
                return True
        else:
            image = db.session.get(CaseImage, args['image_id'])
            if image and not project_is_accessible(image.case.project, user):
                return True
    if args.get('requirement_id') is not None:
        requirement = db.session.get(Requirement, args['requirement_id'])
        if requirement and not project_is_accessible(requirement.version.project, user):
            return True
    if args.get('requirement_image_id') is not None:
        image = db.session.get(RequirementImage, args['requirement_image_id'])
        if image and not project_is_accessible(image.requirement.version.project, user):
            return True
    if args.get('summary_image_id') is not None:
        image = db.session.get(SummarySectionImage, args['summary_image_id'])
        if image and not project_is_accessible(image.summary_section.version.project, user):
            return True
    if args.get('file_id') is not None:
        file_record = db.session.get(RequirementFile, args['file_id'])
        if file_record and not project_is_accessible(file_record.requirement.version.project, user):
            return True
    if args.get('requirement_file_id') is not None:
        file_record = db.session.get(RequirementFile, args['requirement_file_id'])
        if file_record and not project_is_accessible(file_record.requirement.version.project, user):
            return True
    if args.get('summary_section_id') is not None:
        section = db.session.get(SummarySection, args['summary_section_id'])
        if section and not project_is_accessible(section.version.project, user):
            return True
    payload = request.get_json(silent=True) or {}
    if isinstance(payload, dict):
        for key in ('project_id', 'source_project_id', 'target_project_id'):
            if payload.get(key) is not None:
                project_ids.append(payload.get(key))
        for key in ('version_id', 'source_version_id', 'target_version_id'):
            if payload.get(key) is not None:
                version_ids.append(payload.get(key))
        if isinstance(payload.get('case_ids'), list):
            case_ids.extend(payload.get('case_ids'))
    for project_id in project_ids:
        project = db.session.get(Project, project_id)
        if project and not project_is_accessible(project, user):
            return True
    for version_id in version_ids:
        version = db.session.get(Version, version_id)
        if version and not project_is_accessible(version.project, user):
            return True
    if case_ids:
        cases = TestCase.query.filter(TestCase.id.in_(case_ids)).all()
        if any(not project_is_accessible(case.project, user) for case in cases):
            return True
    return False


def require_api_login():
    if not request.path.startswith('/api'):
        return None
    if request.method == 'OPTIONS':
        return None
    endpoint_name = (request.endpoint or '').rsplit('.', 1)[-1]
    if request.path in {'/api/auth/login', '/api/auth/token'} or endpoint_name in {'logout', 'auth_me'}:
        # 刷新页面时前端会先请求 /api/auth/me。先补齐历史数据库字段，避免
        # 老库尚未增加 permissions/is_super_admin 时在查询阶段直接报 500。
        if endpoint_name == 'auth_me':
            initialize_auth_data()
        return None
    user = current_user()
    if not user:
        return jsonify({'success': False, 'message': '请先登录'}), 401
    if request_is_outside_data_scope(user):
        return jsonify({'success': False, 'message': '当前账号无权访问该数据'}), 404
    # 备份包含全库数据，即使某个普通角色被勾选了 view_backup，也不能越过
    # 设置页的超级管理员边界。
    if endpoint_name in {'list_backups', 'restore_backup'} and not is_super_admin_user(user):
        return jsonify({'success': False, 'message': '只有 admin 超级管理员可以访问数据库备份'}), 403
    permission = ENDPOINT_PERMISSIONS.get(endpoint_name)
    if permission and not user_has_permission(user, permission):
        message = '只读账号不可操作' if request.method != 'GET' and permission == 'edit_cases' else '当前账号没有该操作权限'
        return jsonify({'success': False, 'message': message}), 403
    if request.method == 'GET' and endpoint_name not in {'auth_me'} and not user_has_permission(user, 'view_data') and not permission:
        return jsonify({'success': False, 'message': '当前账号没有查看数据权限'}), 403
    return None


def create_database():
    """如果数据库不存在则创建"""
    engine = create_engine(
        f"mysql+pymysql://{config.DB_USER}:{config.DB_PASSWORD}@{config.DB_HOST}:{config.DB_PORT}",
        isolation_level="AUTOCOMMIT"
    )
    with engine.connect() as conn:
        conn.execute(text(f"CREATE DATABASE IF NOT EXISTS {config.DB_NAME} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"))


def init_system_columns(project_id, version_id):
    """初始化指定版本的系统列，列配置严格按版本隔离。"""
    if not version_id:
        return
    columns = CustomColumn.query.filter_by(
        project_id=project_id, version_id=version_id
    ).all()
    if not columns:
        # 兼容尚未完成旧数据迁移的数据库：把历史项目级列归到当前版本。
        legacy = CustomColumn.query.filter_by(
            project_id=project_id, version_id=None
        ).all()
        if legacy:
            for column in legacy:
                column.version_id = version_id
            columns = legacy

    by_key = {column.key: column for column in columns}
    for idx, col in enumerate(SYSTEM_COLUMNS):
        exists = by_key.get(col['key'])
        if not exists:
            legacy = next((column for column in columns
                           if column.name == col['name'] and not column.is_system), None)
            if legacy:
                for case in TestCase.query.filter_by(
                        project_id=project_id, version_id=version_id).all():
                    custom = case.get_custom_fields()
                    if legacy.key in custom:
                        setattr(case, col['key'], custom.pop(legacy.key))
                        case.set_custom_fields(custom)
                legacy.name = col['name']
                legacy.key = col['key']
                legacy.is_system = True
                legacy.width = col['width']
                legacy.sort_order = idx
                by_key[col['key']] = legacy
            else:
                created = CustomColumn(
                    project_id=project_id,
                    version_id=version_id,
                    name=col['name'],
                    key=col['key'],
                    is_system=col['is_system'],
                    is_visible=True,
                    width=col['width'],
                    sort_order=idx
                )
                db.session.add(created)
    db.session.commit()


def query_version_columns(project_id, version_id):
    """返回某个版本的全部列，禁止跨版本读取列配置。"""
    return CustomColumn.query.filter_by(
        project_id=project_id, version_id=version_id
    ).order_by(CustomColumn.sort_order.asc(), CustomColumn.id.asc()).all()



def register_auth_middleware(app):
    """注册 API 登录、数据范围和角色权限校验。"""
    app.before_request(require_api_login)
