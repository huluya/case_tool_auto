# 用例管理平台：内网服务器部署与数据迁移

本包适用于 Windows 内网服务器，应用使用 Flask，数据库使用 MySQL 8。
部署包中的 `migration/case_manager_backup_*.zip` 是完整数据迁移包，包含数据库表数据和图片，不要只导入 `Data_Backup/case_manager.sql`。

## 一、服务器准备

1. 安装 Python 3.8 或更高版本、MySQL 8。
2. 在 MySQL 中创建一个数据库账号，并确保该账号可以创建/修改 `case_manager` 数据库和表。
3. 将本目录完整复制到服务器，例如：

   `D:\case_tool_auto`

4. 在 PowerShell 中进入目录，执行：

   ```powershell
   Set-ExecutionPolicy -Scope Process Bypass
   .\deploy\install_windows.ps1
   ```

5. 编辑根目录 `.env`，至少填写：

   - `DB_HOST`、`DB_PORT`
   - `DB_USER`、`DB_PASSWORD`
   - `DB_NAME`
   - `SECRET_KEY`、`AUTH_TOKEN_SALT`
   - `DELETE_PASSWORD`

   `SECRET_KEY` 和 `AUTH_TOKEN_SALT` 部署后不要随意更换，否则会使现有登录会话和接口 token 失效。

## 二、迁移现有数据

确认应用尚未启动，然后执行：

```powershell
.\deploy\migrate_data.ps1 -ConfirmMigration
```

脚本默认使用 `migration` 目录中的最新全量备份，也可以显式指定文件：

```powershell
.\deploy\migrate_data.ps1 `
  -BackupFile .\migration\case_manager_backup_20261209_040915.zip `
  -ConfirmMigration
```

迁移脚本会：

1. 创建数据库及应用表结构；
2. 对目标库做一次 `restore_safety` 保护备份；
3. 清空并恢复备份中的业务表数据；
4. 恢复项目、版本、用例、列设置、需求记录、账号、权限、合并关系、执行结果和图片；
5. 执行兼容性迁移并补齐缺失的系统账号/角色。

迁移完成后，终端会输出恢复行数、图片数和保护备份路径。首次登录账号以迁移数据中的账号为准；如果使用的是本包内当前备份，默认历史账号通常为 `admin`，密码请以现有部署记录为准。

## 三、启动与访问

```powershell
.\deploy\start_windows.ps1
```

应用监听 `0.0.0.0:5005`。局域网访问地址为：

`http://服务器IP:5005`

如果服务器启用了 Windows 防火墙，需要放行 TCP 5005：

```powershell
New-NetFirewallRule -DisplayName "Case Tool 5005" -Direction Inbound -Protocol TCP -LocalPort 5005 -Action Allow
```

## 四、运行维护

- 日志：`logs/case_manager.log`
- 自动备份：应用启动后每 12 小时执行一次，默认保留 7 天
- 备份目录：`.env` 中的 `BACKUP_DIR`，默认是 `Data_Backup`
- 应用管理员页面也可以查看和回滚自动备份

首次迁移完成后，建议用浏览器抽查：登录、项目/版本、带图片的用例、需求附件和 Excel 导出。

## 五、停止与更新

在运行 PowerShell 窗口按 `Ctrl+C` 停止应用。更新代码前先从管理员页面或 `Data_Backup` 保存一份最新全量备份，再替换应用文件；不要覆盖服务器上的 `.env`、`Data_Backup` 和 `logs`。
