"""认证与页面入口领域。

这里保留 Flask 页面入口和登录相关 API。账号密码使用数据库 ``users`` 表，
密码只保存哈希值；角色权限通过 ``roles`` 表关联，不在前端或路由代码中写死。
登录成功后同时建立 30 天 Flask session 和带盐签名 token，后续请求由共享权限
中间件读取当前用户。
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


from .core import create_auth_token, current_user, initialize_auth_data

bp = Blueprint('auth', __name__)

@bp.route('/')
def index():
    return render_template('index.html')


@bp.route('/login', methods=['POST'])
@bp.route('/api/auth/login', methods=['POST'])
@bp.route('/api/auth/token', methods=['POST'])
def login():
    initialize_auth_data()
    data = request.json or {}
    username = (data.get('username') or '').strip()
    password = data.get('password', '')
    user = User.query.filter_by(username=username, is_active=True).first()
    if user and user.role and user.role.is_active and check_password_hash(user.password_hash, password):
        session.clear()
        session.permanent = True
        session['user_id'] = user.id
        role_data = user.to_dict()
        return jsonify({
            'success': True,
            'data': role_data,
            'token': create_auth_token(user),
            'expires_in': config.AUTH_TOKEN_MAX_AGE,
        })
    return jsonify({'success': False, 'message': '账号或密码错误'}), 401


@bp.route('/api/auth/me', methods=['GET'])
def auth_me():
    user = current_user()
    if not user:
        return jsonify({'success': False, 'message': '登录已失效，请重新登录'}), 401
    return jsonify({'success': True, 'data': user.to_dict()})


@bp.route('/api/auth/logout', methods=['POST'])
def logout():
    user = current_user()
    if user:
        # 让服务端也立即拒绝旧 token；前端随后会同步删除 localStorage token。
        user.token_version = int(user.token_version or 0) + 1
        db.session.commit()
    session.clear()
    return jsonify({'success': True})
