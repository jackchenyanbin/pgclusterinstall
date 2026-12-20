# -*- mode: python ; coding: utf-8 -*-
# 双目标打包：
#   pgdeploy-cli  控制台版（原交互式菜单，main.py）
#   PGDeploy      桌面版（pywebview 内嵌 Web 界面，desktop.py）
# 构建：pyinstaller main.spec

block_cipher = None

# Paramiko 及其依赖的隐藏导入
paramiko_hiddenimports = [
    'paramiko',
    'paramiko.transport',
    'paramiko.client',
    'paramiko.ssh_exception',
    'paramiko.auth_handler',
    'paramiko.channel',
    'paramiko.message',
    'paramiko.pkey',
    'paramiko.rsakey',
    'paramiko.dsskey',
    'paramiko.ecdsakey',
    'paramiko.ed25519key',
    'paramiko.sftp',
    'paramiko.sftp_client',
    'paramiko.agent',
    '_cffi_backend',
    'cryptography',
    'cryptography.hazmat.backends.openssl',
    'cryptography.hazmat.primitives.ciphers',
    'cryptography.hazmat.primitives.asymmetric',
    'cryptography.hazmat.primitives.serialization',
    'cryptography.hazmat.primitives.hashes',
    'cryptography.hazmat.bindings.openssl',
    'bcrypt',
    'nacl',
]

engine_hiddenimports = [
    'pgdeploy', 'pgdeploy.config', 'pgdeploy.context', 'pgdeploy.engine',
    'pgdeploy.pg_impl', 'pgdeploy.ha_impl', 'pgdeploy.offline',
    'pgdeploy.bundle', 'pgdeploy.teardown', 'pgdeploy.status',
    'openpyxl', 'colorama',
]

server_hiddenimports = [
    'server', 'server.app', 'server.store',
    'fastapi', 'uvicorn', 'uvicorn.logging', 'uvicorn.loops',
    'uvicorn.loops.auto', 'uvicorn.protocols', 'uvicorn.protocols.http',
    'uvicorn.protocols.http.auto', 'uvicorn.protocols.websockets',
    'uvicorn.protocols.websockets.auto', 'uvicorn.lifespan',
    'uvicorn.lifespan.on', 'websockets', 'multipart',
]

# AIDBM（aidbm/ subtree）及其依赖的隐藏导入；core/api 包内大量动态导入需全量收集
# collect_submodules 会导入 aidbm.config（模块级建目录），先把数据目录重定向到 data/aidbm/*，
# 与 server/aidbm_bridge.prepare_env 同语义，避免构建期写入 aidbm/ 源码目录
import os as _os
_spec_root = _os.path.dirname(_os.path.abspath(SPEC))
for _k, _v in (("INSTANCE_DIR", "instance"), ("BACKUP_ROOT", "backups"), ("LOG_DIR", "logs")):
    _os.environ.setdefault(_k, _os.path.join(_spec_root, "data", "aidbm", _v))
from PyInstaller.utils.hooks import collect_submodules
aidbm_hiddenimports = [
    'flask', 'apscheduler', 'apscheduler.schedulers.background',
    'apscheduler.triggers.cron', 'apscheduler.triggers.interval',
    'a2wsgi', 'oracledb', 'zstandard', 'watchdog', 'minio',
    'docx', 'reportlab', 'server.aidbm_bridge',
    'config', 'auth', 'app', 'init_db',
] + collect_submodules('core') + collect_submodules('api')

# deploykit 组件插件（含 neo4j/chroma/qdrant 等新组件）全量收集，防冻结包遗漏
server_hiddenimports += collect_submodules('deploykit')

# ---------- CLI ----------
a_cli = Analysis(['main.py'],
                 pathex=['.'],
                 binaries=[],
                 datas=[],
                 hiddenimports=paramiko_hiddenimports + engine_hiddenimports,
                 hookspath=[],
                 runtime_hooks=[],
                 excludes=[],
                 win_no_prefer_redirects=False,
                 win_private_assemblies=False,
                 cipher=block_cipher,
                 noarchive=False)
pyz_cli = PYZ(a_cli.pure, a_cli.zipped_data, cipher=None)
exe_cli = EXE(pyz_cli,
              a_cli.scripts,
              a_cli.binaries,
              a_cli.zipfiles,
              a_cli.datas,
              name='pgdeploy-cli',
              debug=False,
              strip=False,
              upx=True,
              console=True,
              disable_windowed_traceback=False,
              target_arch=None,
              codesign_identity=None,
              entitlements_file=None,
              onefile=True)

# ---------- 桌面 GUI ----------
a_gui = Analysis(['desktop.py'],
                 pathex=['.', 'aidbm'],
                 binaries=[],
                 datas=[('server/static', 'server/static'),
                        # 系统调优脚本（随包分发到目标机执行，LF 原文）
                        ('deploykit/scripts', 'deploykit/scripts'),
                        # 冻结包内 Flask root_path = 解包根，模板/静态需落在根目录
                        ('aidbm/templates', 'templates'),
                        ('aidbm/static', 'static'),
                        ('aidbm/drivers', 'drivers')],
                 hiddenimports=paramiko_hiddenimports + engine_hiddenimports
                 + server_hiddenimports + aidbm_hiddenimports + ['webview'],
                 hookspath=[],
                 runtime_hooks=[],
                 excludes=[],
                 win_no_prefer_redirects=False,
                 win_private_assemblies=False,
                 cipher=block_cipher,
                 noarchive=False)
pyz_gui = PYZ(a_gui.pure, a_gui.zipped_data, cipher=None)
exe_gui = EXE(pyz_gui,
              a_gui.scripts,
              a_gui.binaries,
              a_gui.zipfiles,
              a_gui.datas,
              name='PGDeploy',
              debug=False,
              strip=False,
              upx=True,
              console=False,
              disable_windowed_traceback=False,
              target_arch=None,
              codesign_identity=None,
              entitlements_file=None,
              onefile=True)