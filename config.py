import os
from datetime import timedelta
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# MySQL 配置
DB_HOST = os.getenv('DB_HOST', 'localhost')
DB_PORT = int(os.getenv('DB_PORT', '3306'))
DB_USER = os.getenv('DB_USER', 'root')
DB_PASSWORD = os.getenv('DB_PASSWORD', '123456')
DB_NAME = os.getenv('DB_NAME', 'case_manager')

# 定时全量备份目录。备份文件包含所有表数据及图片二进制，不使用旧的 SQL
# 手动备份目录，避免把两套格式混在一起。
BACKUP_DIR = os.path.join(BASE_DIR, 'Data_Backup')

# 项目删除密码
DELETE_PASSWORD = os.getenv('DELETE_PASSWORD', '000000')

# Flask 会话签名；账号、密码和角色均存储在 MySQL，不再由配置文件维护。
SECRET_KEY = os.getenv('SECRET_KEY', 'case-manager-local-secret-change-me')

# 登录态配置：浏览器会话和 API token 均按 30 天有效。
# token 单独使用盐值，避免把 Flask 会话签名和接口 token 混用；部署时可通过
# AUTH_TOKEN_SALT 环境变量替换默认值。
AUTH_TOKEN_SALT = os.getenv(
    'AUTH_TOKEN_SALT',
    'case-manager-auth-token-salt-change-me',
)
AUTH_TOKEN_MAX_AGE = int(os.getenv('AUTH_TOKEN_MAX_AGE', 30 * 24 * 60 * 60))
SESSION_LIFETIME = timedelta(seconds=AUTH_TOKEN_MAX_AGE)

os.makedirs(BACKUP_DIR, exist_ok=True)

SQLALCHEMY_DATABASE_URI = (
    f"mysql+pymysql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    "?charset=utf8mb4"
)
