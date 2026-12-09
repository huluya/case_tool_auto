"""用例管理平台启动入口。

业务代码按领域放在 ``backend`` 包中：

* ``core``：应用共享能力、权限校验、数据范围和系统列初始化；
* ``project_routes``：项目、版本、需求记录、列设置及合并单元格；
* ``case_routes``：用例、导入导出、执行总结、图片和剪贴板操作；
* ``backup``：数据库全量备份、回滚和定时任务；
* ``migrations``：数据库兼容迁移与 ``flask init-db`` 命令。

这里只负责组装 Flask 应用，保留原来的 ``python app.py`` 启动方式和端口。
"""

import os

from flask import Flask

import config
from models import db
from backend.auth_routes import bp as auth_blueprint
from backend.admin_routes import bp as admin_blueprint
from backend.backup import bp as backup_blueprint, start_backup_scheduler
from backend.case_routes import bp as case_blueprint
from backend.core import (
    configure_logging,
    create_database,
    initialize_auth_data,
    register_auth_middleware,
)
from backend.migrations import migrate_sort_order, register_database_cli
from backend.project_routes import bp as project_blueprint


def create_app():
    """创建并组装应用。

    组装顺序保持稳定：先注册数据库扩展和日志，再注册认证、项目、用例、
    备份蓝图，最后挂载认证中间件、迁移命令和定时备份线程。这里不直接写
    业务逻辑，也不创建第二个数据库连接；所有模块继续共享根目录 models.py
    中的同一个 ``db`` 实例，因此拆分后仍兼容原来的 ``python app.py`` 启动方式。
    """
    application = Flask(__name__)
    application.config['SQLALCHEMY_DATABASE_URI'] = config.SQLALCHEMY_DATABASE_URI
    application.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    application.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024
    application.config['PERMANENT_SESSION_LIFETIME'] = config.SESSION_LIFETIME
    application.secret_key = config.SECRET_KEY

    db.init_app(application)
    configure_logging(application)

    application.register_blueprint(auth_blueprint)
    application.register_blueprint(admin_blueprint)
    application.register_blueprint(project_blueprint)
    application.register_blueprint(case_blueprint)
    application.register_blueprint(backup_blueprint)

    register_auth_middleware(application)
    register_database_cli(application)
    start_backup_scheduler(application)
    return application


app = create_app()


if __name__ == '__main__':
    with app.app_context():
        create_database()
        initialize_auth_data()
        migrate_sort_order()
    app.logger.info(
        '用例管理平台启动，日志文件：%s',
        os.path.join(config.BASE_DIR, 'logs', 'case_manager.log'),
    )
    # 保留原有 PyCharm 运行方式：关闭自动重载，避免日志出现在子进程。
    app.run(host='0.0.0.0', port=5005, debug=True, use_reloader=False)
