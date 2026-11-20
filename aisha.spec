# -*- mode: python ; coding: utf-8 -*-

from PyInstaller.building.build_main import Analysis
import sys

block_cipher = None

a = Analysis(
    ['src/aisha/__main__.py'],
    pathex=['E:\\4. DEVELOPMENT\\3. Unpublished\\AISHA'],
    binaries=[],
    datas=[
        ('src/aisha/assets/webui', 'aisha/assets/webui'),
        ('src/aisha/providers/catalog.json', 'aisha/providers'),
        ('.env', '.'),
        ('aisha.toml', '.'),
    ],
    hiddenimports=[
        'aisha.core.context',
        'aisha.core.execution',
        'aisha.core.routing',
        'aisha.core.gates',
        'aisha.core.memory',
        'aisha.core.observability',
        'aisha.core.ui',
        'aisha.core.browser',
        'aisha.core.hal',
        'aisha.mcp.client',
        'aisha.tools.mcp_tool',
        'aisha.tools.app_gen',
        'aisha.auth',
        'aisha.checkpoints',
        'aisha.hooks',
        'aisha.refs',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='AISHA',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
)
