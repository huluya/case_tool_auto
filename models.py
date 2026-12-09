from flask_sqlalchemy import SQLAlchemy
from datetime import datetime
import json
import re
from sqlalchemy.dialects.mysql import LONGBLOB

db = SQLAlchemy()


_CASE_IMAGE_TAG_PATTERN = re.compile(r'<img\b[^>]*>', re.IGNORECASE)


def normalize_case_image_markup(value, images, fallback_index):
    """将用例正文中的图片引用校正到该用例实际拥有的图片记录。

    历史数据可能因为导入、复制版本或图片记录迁移，保留了已经不存在的
    ``data-image-id``。图片本体仍在 ``case_images`` 中时，按正文里的图片
    顺序绑定当前用例图片，并同步修正 src，避免页面显示损坏图片。
    """
    if not isinstance(value, str) or not value or '<img' not in value.lower():
        return value
    available_images = [image for image in images if image.image_data]
    if not available_images:
        return value
    valid_images = {str(image.id): image for image in available_images}

    def replace_tag(match):
        tag = match.group(0)
        image_match = re.search(
            r'data-image-id\s*=\s*["\'](\d+)["\']', tag, re.IGNORECASE
        )
        image = valid_images.get(image_match.group(1)) if image_match else None
        if image is None:
            index = min(fallback_index[0], len(available_images) - 1)
            image = available_images[index]
            fallback_index[0] += 1

        content_url = f'/api/images/{image.id}/content'
        if image_match:
            tag = re.sub(
                r'(data-image-id\s*=\s*["\'])\d+(["\'])',
                lambda item: f'{item.group(1)}{image.id}{item.group(2)}',
                tag,
                flags=re.IGNORECASE,
            )
        else:
            tag = tag[:-1] + f' data-image-id="{image.id}">' \
                if tag.endswith('>') else tag
        if re.search(r'src\s*=', tag, re.IGNORECASE):
            tag = re.sub(
                r'(src\s*=\s*["\'])[^"\']*(["\'])',
                lambda item: f'{item.group(1)}{content_url}{item.group(2)}',
                tag,
                flags=re.IGNORECASE,
            )
        else:
            tag = tag[:-1] + f' src="{content_url}">' \
                if tag.endswith('>') else tag
        return tag

    return _CASE_IMAGE_TAG_PATTERN.sub(replace_tag, value)


class Role(db.Model):
    __tablename__ = 'roles'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String(50), nullable=False)
    status = db.Column(db.Integer, nullable=False, unique=True)  # 0只读，1测试，2管理员
    description = db.Column(db.String(255), nullable=False, default='')
    # 权限由角色表维护，应用只读取这些字段，不根据角色名称或状态码硬编码判断。
    can_write = db.Column(db.Boolean, nullable=True, default=None)
    can_manage = db.Column(db.Boolean, nullable=True, default=None)
    # JSON 对象保存角色权限，例如 {"view_data": true, "edit_cases": true}。
    # 权限必须落库，新增角色或修改角色后无需改代码即可生效。
    permissions = db.Column(db.Text, nullable=False, default='{}')
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.now)

    users = db.relationship('User', backref='role', lazy=True)


class User(db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    username = db.Column(db.String(100), nullable=False, unique=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role_id = db.Column(db.Integer, db.ForeignKey('roles.id'), nullable=False)
    # 数据范围由账号记录维护。shared 为正式账号共用数据，其他值表示独立演示/客户空间。
    data_scope = db.Column(db.String(100), nullable=False, default='shared')
    # 只有这个字段为真且账号名为 admin 的账号可以进入“设置”管理账号和角色。
    # 该字段用于保护超级管理员，不向账号管理列表展示。
    is_super_admin = db.Column(db.Boolean, nullable=False, default=False)
    # 每次退出登录或修改密码都会递增，令旧 token 立即失效。
    token_version = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    def to_dict(self):
        role = self.role
        try:
            permissions = json.loads(role.permissions or '{}') if role else {}
        except (TypeError, ValueError):
            permissions = {}
        return {
            'id': self.id,
            'username': self.username,
            'status': role.status if role else None,
            'role_status': role.status if role else None,
            'role_name': role.name if role else '',
            'can_write': bool(role.can_write) if role and role.can_write is not None else False,
            'can_manage': bool(role.can_manage) if role and role.can_manage is not None else False,
            'permissions': [key for key, enabled in permissions.items() if enabled],
            'is_super_admin': bool(self.is_super_admin),
            'data_scope': self.data_scope or 'shared',
            'is_active': self.is_active,
        }


class Project(db.Model):
    __tablename__ = 'projects'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String(255), nullable=False, unique=True)
    description = db.Column(db.Text, default='')
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    data_scope = db.Column(db.String(100), nullable=False, default='shared')
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    versions = db.relationship('Version', backref='project', lazy=True, cascade='all, delete-orphan')
    columns = db.relationship('CustomColumn', backref='project', lazy=True, cascade='all, delete-orphan')
    cases = db.relationship('TestCase', backref='project', lazy=True, cascade='all, delete-orphan')
    merges = db.relationship('CaseMerge', backref='project', lazy=True, cascade='all, delete-orphan')
    summary_sections = db.relationship('SummarySection', backref='project', lazy=True, cascade='all, delete-orphan')

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'description': self.description,
            'sort_order': self.sort_order,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S') if self.updated_at else None,
        }


class Version(db.Model):
    __tablename__ = 'versions'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    version_name = db.Column(db.String(100), nullable=False, default='默认版本')
    sort_order = db.Column(db.Integer, default=0)
    # 是否固定当前版本用例表的列标题；列设置必须按版本独立保存。
    sticky_header = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=datetime.now)

    cases = db.relationship('TestCase', backref='version', lazy=True, cascade='all, delete-orphan')
    merges = db.relationship('CaseMerge', backref='version', lazy=True, cascade='all, delete-orphan')
    columns = db.relationship('CustomColumn', backref='version', lazy=True, cascade='all, delete-orphan')
    requirements = db.relationship('Requirement', backref='version', lazy=True, cascade='all, delete-orphan')
    summary_sections = db.relationship('SummarySection', backref='version', lazy=True, cascade='all, delete-orphan')

    def to_dict(self):
        # 需求记录按钮需要区分“只有标题的空记录”和“确实有正文/附件的记录”。
        # 这里返回汇总状态，避免前端为了显示颜色逐条请求需求正文。
        has_requirement_content = any(
            requirement.has_content() for requirement in self.requirements
        )
        return {
            'id': self.id,
            'project_id': self.project_id,
            'version_name': self.version_name,
            'sort_order': self.sort_order,
            'sticky_header': bool(self.sticky_header),
            'has_requirement_content': has_requirement_content,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }


class SummarySection(db.Model):
    """当前版本的人工总结项，例如“风险”“遗留问题”等。"""
    __tablename__ = 'summary_sections'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    version_id = db.Column(db.Integer, db.ForeignKey('versions.id'), nullable=False)
    title = db.Column(db.String(255), nullable=False, default='自定义总结')
    content = db.Column(db.Text, nullable=False, default='')
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    images = db.relationship(
        'SummarySectionImage', backref='summary_section', lazy=True,
        cascade='all, delete-orphan'
    )

    def to_dict(self):
        return {
            'id': self.id,
            'project_id': self.project_id,
            'version_id': self.version_id,
            'title': self.title or '自定义总结',
            'content': self.content or '',
            'sort_order': self.sort_order,
            'images': [image.to_dict() for image in self.images],
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S') if self.updated_at else None,
        }


class SummarySectionImage(db.Model):
    """自定义总结中的图片，图片本体保存在 MySQL。"""
    __tablename__ = 'summary_section_images'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    summary_section_id = db.Column(db.Integer, db.ForeignKey('summary_sections.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False, default='总结图片')
    image_data = db.Column(LONGBLOB, nullable=False)
    mime_type = db.Column(db.String(100), nullable=False, default='application/octet-stream')
    created_at = db.Column(db.DateTime, default=datetime.now)

    def to_dict(self):
        return {
            'id': self.id,
            'summary_section_id': self.summary_section_id,
            'filename': self.filename,
            'mime_type': self.mime_type or 'application/octet-stream',
            'content_url': f'/api/summary-images/{self.id}/content',
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }


class CustomColumn(db.Model):
    __tablename__ = 'custom_columns'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    # 列配置属于具体版本，不能在同一项目的不同版本之间互相覆盖。
    version_id = db.Column(db.Integer, db.ForeignKey('versions.id'), nullable=True)
    name = db.Column(db.String(100), nullable=False)       # 显示名称
    key = db.Column(db.String(100), nullable=False)         # 字段标识
    is_system = db.Column(db.Boolean, default=False)        # 是否系统预设列
    is_visible = db.Column(db.Boolean, default=True)        # 是否显示
    width = db.Column(db.Integer, default=120)              # 列宽 px
    sort_order = db.Column(db.Integer, default=0)           # 排序
    text_align = db.Column(db.String(10), nullable=False, default='left')  # left/center/right
    aggregate_type = db.Column(db.String(20), nullable=False, default='')  # '' 或 sum：数字求和列
    # 仅优先级系统列使用：codes=P0/P1/P2/P3，levels=重要/高/中/低。
    # 这里只保存显示模式，不改写历史用例中的优先级原始值。
    priority_mode = db.Column(db.String(20), nullable=False, default='codes')
    created_at = db.Column(db.DateTime, default=datetime.now)

    def to_dict(self):
        return {
            'id': self.id,
            'project_id': self.project_id,
            'version_id': self.version_id,
            'name': self.name,
            'key': self.key,
            'is_system': self.is_system,
            'is_visible': self.is_visible,
            'width': self.width,
            'sort_order': self.sort_order,
            'text_align': self.text_align or 'left',
            'aggregate_type': self.aggregate_type or '',
            'priority_mode': self.priority_mode or 'codes',
        }


class TestCase(db.Model):
    __tablename__ = 'test_cases'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    version_id = db.Column(db.Integer, db.ForeignKey('versions.id'), nullable=False)
    case_no = db.Column(db.String(100), nullable=False, default='')
    module = db.Column(db.Text, default='')
    title = db.Column(db.Text, default='')
    precondition = db.Column(db.Text, default='')
    steps = db.Column(db.Text, default='')
    expected_result = db.Column(db.Text, default='')
    priority = db.Column(db.String(50), default='')
    status = db.Column(db.String(50), default='未执行')      # 通过/失败/未执行/阻塞/跳过
    remark = db.Column(db.Text, default='')
    custom_fields = db.Column(db.Text, default='{}')         # JSON 存储自定义列数据
    sort_order = db.Column(db.Integer, default=0)            # 行排序
    # 每条用例独立保存表格行高（像素），避免刷新或切换版本后丢失排版。
    row_height = db.Column(db.Integer, nullable=False, default=36)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    images = db.relationship('CaseImage', backref='case', lazy=True, cascade='all, delete-orphan')

    def get_custom_fields(self):
        try:
            return json.loads(self.custom_fields or '{}')
        except Exception:
            return {}

    def set_custom_fields(self, fields):
        self.custom_fields = json.dumps(fields, ensure_ascii=False)

    def to_dict(self, columns=None):
        data = {
            'id': self.id,
            'project_id': self.project_id,
            'version_id': self.version_id,
            'case_no': self.case_no,
            'module': self.module,
            'title': self.title,
            'precondition': self.precondition,
            'steps': self.steps,
            'expected_result': self.expected_result,
            'priority': self.priority,
            'status': self.status,
            'remark': self.remark,
            'row_height': self.row_height or 36,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S') if self.updated_at else None,
        }
        # 兼容历史数据中失效的图片 ID；系统字段和自定义字段统一校正，
        # 列表、编辑窗口、总结和导出读取到的内容保持一致。
        case_images = list(self.images or [])
        image_fallback_index = [0]
        for field_name in (
            'module', 'title', 'precondition', 'steps',
            'expected_result', 'remark',
        ):
            data[field_name] = normalize_case_image_markup(
                data[field_name], case_images, image_fallback_index
            )
        custom = {
            key: normalize_case_image_markup(value, case_images, image_fallback_index)
            for key, value in self.get_custom_fields().items()
        }
        data['custom_fields'] = custom
        # 列表页需要直接拿到用例附件，才能在对应行展示缩略图。
        data['images'] = [image.to_dict() for image in case_images]
        if columns:
            for col in columns:
                if not col['is_system'] and col['key'] not in data:
                    data[col['key']] = custom.get(col['key'], '')
        return data


class Requirement(db.Model):
    """版本下独立的需求记录，不参与用例列、执行结果和用例编号逻辑。"""
    __tablename__ = 'requirements'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    version_id = db.Column(db.Integer, db.ForeignKey('versions.id'), nullable=False)
    title = db.Column(db.String(255), nullable=False, default='')
    record_type = db.Column(db.String(20), nullable=False, default='memo')  # memo/text/table/image
    content = db.Column(db.Text, nullable=False, default='')
    table_data = db.Column(db.Text, nullable=False, default='[]')
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    images = db.relationship('RequirementImage', backref='requirement', lazy=True, cascade='all, delete-orphan')
    files = db.relationship('RequirementFile', backref='requirement', lazy=True, cascade='all, delete-orphan')

    def get_table_data(self):
        try:
            value = json.loads(self.table_data or '[]')
            return value if isinstance(value, list) else []
        except Exception:
            return []

    def set_table_data(self, value):
        self.table_data = json.dumps(value if isinstance(value, list) else [], ensure_ascii=False)

    def has_content(self):
        """判断需求是否存在可展示内容，而不是只判断是否创建过记录。"""
        raw = str(self.content or '')
        # 编辑器保存的空正文通常是 <p><br></p>，需要按空内容处理。
        visible_text = re.sub(r'<[^>]*>', ' ', raw)
        visible_text = visible_text.replace('&nbsp;', ' ').strip()
        return bool(
            visible_text
            or re.search(r'<(?:img|table)\b', raw, re.IGNORECASE)
            # 只查询附件 ID，不把图片/文件二进制加载到版本列表接口中。
            or db.session.query(RequirementImage.id).filter_by(requirement_id=self.id).first()
            or db.session.query(RequirementFile.id).filter_by(requirement_id=self.id).first()
            or self.get_table_data()
        )

    def to_dict(self):
        return {
            'id': self.id,
            'project_id': self.project_id,
            'version_id': self.version_id,
            'title': self.title,
            'record_type': self.record_type or 'text',
            'content': self.content or '',
            'table_data': self.get_table_data(),
            'sort_order': self.sort_order,
            'images': [image.to_dict() for image in self.images],
            'files': [file.to_dict() for file in self.files],
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S') if self.updated_at else None,
        }


class RequirementImage(db.Model):
    """需求记录图片，图片本体继续存 MySQL，不落地 uploads 文件夹。"""
    __tablename__ = 'requirement_images'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    requirement_id = db.Column(db.Integer, db.ForeignKey('requirements.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False, default='')
    image_data = db.Column(LONGBLOB, nullable=False)
    mime_type = db.Column(db.String(100), nullable=False, default='application/octet-stream')
    created_at = db.Column(db.DateTime, default=datetime.now)

    def to_dict(self):
        return {
            'id': self.id,
            'requirement_id': self.requirement_id,
            'filename': self.filename,
            'mime_type': self.mime_type or 'application/octet-stream',
            'content_url': f'/api/requirement-images/{self.id}/content',
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }


class RequirementFile(db.Model):
    """需求记录的通用文件附件，文件本体存 MySQL，不限制扩展名或 MIME 类型。"""
    __tablename__ = 'requirement_files'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    requirement_id = db.Column(db.Integer, db.ForeignKey('requirements.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False, default='需求文件')
    file_data = db.Column(LONGBLOB, nullable=False)
    mime_type = db.Column(db.String(100), nullable=False, default='application/octet-stream')
    file_size = db.Column(db.BigInteger, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.now)

    def to_dict(self):
        return {
            'id': self.id,
            'requirement_id': self.requirement_id,
            'filename': self.filename,
            'mime_type': self.mime_type or 'application/octet-stream',
            'file_size': int(self.file_size or 0),
            'content_url': f'/api/requirement-files/{self.id}/content',
            'download_url': f'/api/requirement-files/{self.id}/content?download=1',
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }


class CaseMerge(db.Model):
    """保存表格中的合并单元格范围（当前支持同一列的连续行合并）。"""
    __tablename__ = 'case_merges'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    version_id = db.Column(db.Integer, db.ForeignKey('versions.id'), nullable=False)
    column_key = db.Column(db.String(100), nullable=False)
    case_ids = db.Column(db.Text, nullable=False, default='[]')
    created_at = db.Column(db.DateTime, default=datetime.now)

    def get_case_ids(self):
        try:
            values = json.loads(self.case_ids or '[]')
            return [int(value) for value in values]
        except (TypeError, ValueError, json.JSONDecodeError):
            return []

    def set_case_ids(self, case_ids):
        self.case_ids = json.dumps([int(case_id) for case_id in case_ids])

    def to_dict(self):
        return {
            'id': self.id,
            'project_id': self.project_id,
            'version_id': self.version_id,
            'column_key': self.column_key,
            'case_ids': self.get_case_ids(),
        }


class CaseImage(db.Model):
    __tablename__ = 'case_images'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    test_case_id = db.Column(db.Integer, db.ForeignKey('test_cases.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    # image_data 保存图片本体；file_path 仅作为旧数据库结构中的遗留字段保留，应用不再使用。
    file_path = db.Column(db.String(500), nullable=False, default='')
    image_data = db.Column(LONGBLOB, nullable=True)
    mime_type = db.Column(db.String(100), nullable=False, default='application/octet-stream')
    created_at = db.Column(db.DateTime, default=datetime.now)

    def to_dict(self):
        return {
            'id': self.id,
            'test_case_id': self.test_case_id,
            'filename': self.filename,
            'mime_type': self.mime_type or 'application/octet-stream',
            'content_url': f'/api/images/{self.id}/content',
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }


# 系统预设列定义
SYSTEM_COLUMNS = [
    {'key': 'case_no', 'name': '用例序号', 'width': 120, 'is_system': True},
    {'key': 'module', 'name': '模块', 'width': 120, 'is_system': True},
    {'key': 'title', 'name': '标题', 'width': 200, 'is_system': True},
    {'key': 'precondition', 'name': '前置条件', 'width': 220, 'is_system': True},
    {'key': 'steps', 'name': '步骤', 'width': 250, 'is_system': True},
    {'key': 'expected_result', 'name': '预期结果', 'width': 220, 'is_system': True},
    {'key': 'priority', 'name': '优先级', 'width': 100, 'is_system': True},
    {'key': 'status', 'name': '执行结果', 'width': 120, 'is_system': True},
    {'key': 'remark', 'name': '备注', 'width': 200, 'is_system': True},
]

PRIORITY_DISPLAY_MODES = {
    'codes': ('P0', 'P1', 'P2', 'P3'),
    'levels': ('重要', '高', '中', '低'),
}

STATUS_LIST = ['通过', '失败', '未执行', '阻塞', '跳过']
