# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 6.x spec — builds two onefile binaries into releases/:
#   AISHA.exe      console CLI (aisha serve / chat / doctor / …)
#   AISHA-GUI.exe  windowed: background server + native desktop window

import os
import sys

block_cipher = None   # kept for readability; bytecode encryption is gone in 6.x

ROOT = os.path.abspath(os.getcwd())


def _data(rel, dest):
    """Include a data file/dir only when it exists (CI has no .env)."""
    src = os.path.join(ROOT, rel)
    return (rel, dest) if os.path.exists(src) else None


DATAS = [
    d for d in (
        _data('src/aisha/assets/webui', 'aisha/assets/webui'),
        _data('src/aisha/providers/catalog.json', 'aisha/providers'),
        _data('.env', '.'),
        _data('aisha.toml', '.'),
    ) if d
]

COMMON = dict(
    pathex=['.'],
    binaries=[],
    datas=DATAS,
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
        'aisha.core.vector_memory',
        'aisha.core.harness_sync',
        'aisha.core.kanban',
        'aisha.core.model_router',
        'aisha.mcp.client',
        'aisha.tools.mcp_tool',
        'aisha.tools.app_gen',
        'aisha.auth',
        'aisha.checkpoints',
        'aisha.hooks',
        'aisha.refs',
        'aisha.bots.manifest',
        'aisha.bots.manager',
        'aisha.providers.health',
        'aisha.providers.discovery',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # chromadb pulls a huge optional dep tree (torch/transformers/polars/…)
    # that is NOT needed for the default onnxruntime embedding — excluding
    # it keeps the exe buildable and small.
    excludes=[
        'polars', 'duckdb', 'torch', 'torchgen', 'transformers', 'tokenizers',
        'accelerate', 'bitsandbytes', 'sentencepiece', 'tiktoken',
        'sklearn', 'scipy', 'matplotlib', 'numba', 'llvmlite', 'sympy',
        'networkx', 'openpyxl', 'xlrd', 'xlsxwriter', 'joblib',
        'onnxruntime.transformers',
        'langchain', 'langchain_core', 'langchain_openai', 'langsmith',
        'redis', 'boto3', 'botocore', 's3transfer',
        'azure', 'msal', 'jwt', 'opentelemetry', 'grpc',
        'yt_dlp', 'mutagen', 'curl_cffi',
        'Cython', 'lxml', 'bs4', 'html5lib',
        'pandas', 'polars._utils',
    ],
    noarchive=False,
)

# ── console CLI ────────────────────────────────────────────────────────────
a = Analysis(['pyi_entry.py'], **COMMON)
pyz_a = PYZ(a.pure)

exe_cli = EXE(
    pyz_a,
    a.scripts,
    a.binaries,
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
    icon='src/aisha/assets/app.ico',
)

# ── windowed GUI (server in background + native window) ───────────────────
g = Analysis(['pyi_gui.py'], **COMMON)
pyz_g = PYZ(g.pure)

exe_gui = EXE(
    pyz_g,
    g.scripts,
    g.binaries,
    g.datas,
    [],
    name='AISHA-GUI',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='src/aisha/assets/app.ico',
)
