"""管理员设置领域。

这里集中处理设置页下的账号和角色管理，不把管理接口塞回启动入口或项目业务
模块。账号密码仍然只保存 Werkzeug 哈希；角色权限以 JSON 存在 roles.permissions
字段，前端只是编辑权限，不承担真正的鉴权职责。
"""
import json

from flask import Blueprint, jsonify, request
from sqlalchemy import func
from werkzeug.security import generate_password_hash

from models import db, Role, User
from .core import PERMISSION_DEFINITIONS, current_user, is_super_admin_user, role_permission_set


bp = Blueprint('admin_settings', __name__)


def _guard():
    """设置页只允许 users.is_super_admin 账号访问。"""
    user = current_user()
    if not is_super_admin_user(user):
        return None, (jsonify({'success': False, 'message': '只有超级管理员可以访问设置'}), 403)
    return user, None


def _permission_dict(value):
    """清洗前端权限提交，只允许后端定义过的权限进入数据库。"""
    if isinstance(value, dict):
        return {
            key: bool(value.get(key))
            for key in PERMISSION_DEFINITIONS
            if value.get(key) is not None
        }
    if isinstance(value, list):
        selected = set(value)
        return {key: key in selected for key in PERMISSION_DEFINITIONS}
    return {}


def _role_dict(role):
    try:
        permissions = json.loads(role.permissions or '{}')
    except (TypeError, ValueError):
        permissions = {}
    if not isinstance(permissions, dict):
        permissions = {key: key in role_permission_set(role) for key in PERMISSION_DEFINITIONS}
    return {
        'id': role.id,
        'name': role.name,
        'status': role.status,
        'description': role.description or '',
        'permissions': [key for key, enabled in permissions.items() if enabled],
        'permission_map': permissions,
        'can_write': bool(role.can_write),
        'can_manage': bool(role.can_manage),
        'is_active': bool(role.is_active),
        'user_count': User.query.filter_by(role_id=role.id).count(),
        'created_at': role.created_at.strftime('%Y-%m-%d %H:%M:%S') if role.created_at else None,
    }


@bp.route('/api/admin/permission-definitions', methods=['GET'])
def permission_definitions():
    _, error = _guard()
    if error:
        return error
    return jsonify({'success': True, 'data': [
        {'key': key, 'label': label} for key, label in PERMISSION_DEFINITIONS.items()
    ]})


@bp.route('/api/admin/users', methods=['GET'])
def list_users():
    _, error = _guard()
    if error:
        return error
    # 超级管理员永远不出现在账号管理列表，避免被误改或删除。
    users = User.query.filter(User.is_super_admin.is_(False)).order_by(User.username.asc()).all()
    return jsonify({'success': True, 'data': [user.to_dict() for user in users]})


@bp.route('/api/admin/users', methods=['POST'])
def create_user():
    _, error = _guard()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    if not username or not password:
        return jsonify({'success': False, 'message': '账号和密码不能为空'}), 400
    if username.lower() == 'admin' or User.query.filter_by(username=username).first():
        return jsonify({'success': False, 'message': '账号已存在或受保护'}), 400
    role = db.session.get(Role, data.get('role_id'))
    if not role or not role.is_active:
        return jsonify({'success': False, 'message': '角色不存在或已停用'}), 400
    user = User(
        username=username,
        password_hash=generate_password_hash(password),
        role_id=role.id,
        data_scope=(data.get('data_scope') or 'shared').strip() or 'shared',
        is_active=bool(data.get('is_active', True)),
        is_super_admin=False,
    )
    db.session.add(user)
    db.session.commit()
    return jsonify({'success': True, 'data': user.to_dict()})


@bp.route('/api/admin/users/<int:user_id>', methods=['PUT'])
def update_user(user_id):
    _, error = _guard()
    if error:
        return error
    user = db.session.get(User, user_id)
    if not user or user.is_super_admin:
        return jsonify({'success': False, 'message': '账号不存在或不可修改'}), 404
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or user.username).strip()
    if not username or username.lower() == 'admin':
        return jsonify({'success': False, 'message': '账号名称无效'}), 400
    duplicate = User.query.filter(User.username == username, User.id != user.id).first()
    if duplicate:
        return jsonify({'success': False, 'message': '账号已存在'}), 400
    if 'role_id' in data:
        role = db.session.get(Role, data.get('role_id'))
        if not role or not role.is_active:
            return jsonify({'success': False, 'message': '角色不存在或已停用'}), 400
        user.role_id = role.id
    user.username = username
    if 'data_scope' in data:
        user.data_scope = (data.get('data_scope') or 'shared').strip() or 'shared'
    if 'is_active' in data:
        user.is_active = bool(data.get('is_active'))
    if data.get('password'):
        user.password_hash = generate_password_hash(data['password'])
        user.token_version = int(user.token_version or 0) + 1
    db.session.commit()
    return jsonify({'success': True, 'data': user.to_dict()})


@bp.route('/api/admin/users/<int:user_id>', methods=['DELETE'])
def delete_user(user_id):
    _, error = _guard()
    if error:
        return error
    user = db.session.get(User, user_id)
    if not user or user.is_super_admin:
        return jsonify({'success': False, 'message': '账号不存在或不可删除'}), 404
    db.session.delete(user)
    db.session.commit()
    return jsonify({'success': True})


@bp.route('/api/admin/roles', methods=['GET'])
def list_roles():
    _, error = _guard()
    if error:
        return error
    roles = Role.query.order_by(Role.status.asc(), Role.id.asc()).all()
    return jsonify({'success': True, 'data': [_role_dict(role) for role in roles]})


@bp.route('/api/admin/roles', methods=['POST'])
def create_role():
    _, error = _guard()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'success': False, 'message': '角色名称不能为空'}), 400
    if Role.query.filter_by(name=name).first():
        return jsonify({'success': False, 'message': '角色名称已存在'}), 400
    max_status = db.session.query(func.max(Role.status)).scalar()
    permissions = _permission_dict(data.get('permissions'))
    role = Role(
        name=name,
        status=(max_status if max_status is not None else 3) + 1,
        description=(data.get('description') or '').strip(),
        permissions=json.dumps(permissions, ensure_ascii=False),
        can_write=bool(permissions.get('edit_cases')),
        can_manage=bool(permissions.get('edit_project') or permissions.get('edit_version')),
        is_active=bool(data.get('is_active', True)),
    )
    db.session.add(role)
    db.session.commit()
    return jsonify({'success': True, 'data': _role_dict(role)})


@bp.route('/api/admin/roles/<int:role_id>', methods=['PUT'])
def update_role(role_id):
    _, error = _guard()
    if error:
        return error
    role = db.session.get(Role, role_id)
    if not role:
        return jsonify({'success': False, 'message': '角色不存在'}), 404
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or role.name).strip()
    if not name:
        return jsonify({'success': False, 'message': '角色名称不能为空'}), 400
    duplicate = Role.query.filter(Role.name == name, Role.id != role.id).first()
    if duplicate:
        return jsonify({'success': False, 'message': '角色名称已存在'}), 400
    role.name = name
    if 'description' in data:
        role.description = (data.get('description') or '').strip()
    if 'permissions' in data:
        permissions = _permission_dict(data.get('permissions'))
        role.permissions = json.dumps(permissions, ensure_ascii=False)
        role.can_write = bool(permissions.get('edit_cases'))
        role.can_manage = bool(permissions.get('edit_project') or permissions.get('edit_version'))
    if 'is_active' in data:
        role.is_active = bool(data.get('is_active'))
    db.session.commit()
    return jsonify({'success': True, 'data': _role_dict(role)})


@bp.route('/api/admin/roles/<int:role_id>', methods=['DELETE'])
def delete_role(role_id):
    _, error = _guard()
    if error:
        return error
    role = db.session.get(Role, role_id)
    if not role:
        return jsonify({'success': False, 'message': '角色不存在'}), 404
    if role.status in {0, 1, 2, 3}:
        return jsonify({'success': False, 'message': '系统内置角色不能删除，可编辑权限或停用'}), 400
    if User.query.filter_by(role_id=role.id).first():
        return jsonify({'success': False, 'message': '该角色仍有账号使用，不能删除'}), 400
    db.session.delete(role)
    db.session.commit()
    return jsonify({'success': True})
