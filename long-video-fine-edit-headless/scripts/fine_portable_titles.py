"""Use the audited RC19 layout library, replacing only the Title raster backend."""
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
from contextlib import contextmanager
from importlib.metadata import version
from functools import wraps
from threading import Timer, RLock

ROOT = Path(__file__).resolve().parents[1]
ENGINE = 'd0817c8d6af723ed9c61f42f3d38c519db0861422ed448063302d5087256dd05'
LOCK = RLock()
REQUIRED = {'numpy': '2.5.5', 'Pillow': '13.0.0', 'fonttools': '4.69.1'}

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def checked(root, files):
    for name, expected in files.items():
        f = root/name
        if not f.is_file() or sha(f) != expected:
            raise ValueError('文件缺失或版本不匹配，已停止飞标生成 '+str(f))

def preflight():
    manifest = json.loads((ROOT/'PACKAGE.json').read_text('utf8'))
    if manifest['flying_titles']['engine_sha256'] != ENGINE:
        raise ValueError('内置飞标版本与安装清单不一致')
    files = manifest['files']
    checked(ROOT, {name: files[name] for name in (
        'scripts/raster.cjs', 'scripts/fine_title_geometry.py', 'assets/core/ffmpeg-core.js',
        'assets/core/ffmpeg-core.wasm', 'assets/core/package.json',
        'assets/static-titles/static-overlays-index.json')})
    if sys.version_info[:2] != (3,12):
        raise ValueError('请使用 Python 3.12 和随包 requirements.txt')
    for module, expected in REQUIRED.items():
        if version(module) != expected:
            raise ValueError(f'{module} 应为 {expected}，请使用飞标专用环境')
    node=shutil.which('node')
    if not node or int(subprocess.check_output([node,'-p','process.versions.node.split(".")[0]'],timeout=10))<18:
        raise ValueError('需要 Node.js 18 或以上运行本地 WebAssembly')
    return node

class Raster:
    def __init__(self,node):
        self.node=node
        self.proc=None
        self.count=0
        self.calls=0
    def close(self):
        if self.proc:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()
            self.proc=None
    def render(self,runtime,directory,raster,ass,output):
        from PIL import Image
        from fine_title_headless import visible_box
        # The WASM heap persists across exec calls. Bound it even for a single
        # long fit search, and never carry a failed instance into another job.
        if self.calls>=24:
            self.close()
        if not self.proc:
            self.calls=0
            env={k:v for k,v in os.environ.items() if k not in ('NODE_OPTIONS','NODE_PATH')}
            self.proc=subprocess.Popen([self.node,str(ROOT/'scripts/raster.cjs')],
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding='utf8',env=env)
        out=(directory/output).resolve()
        faces=[str(f.resolve()) for f in sorted((directory/'fonts').glob('RC19Title*.ttf'))]
        if not faces or '\\fnRC19Title' not in ass:
            raise ValueError('未绑定飞标专用字体')
        req={'ass':ass,'size':list(raster),'faces':faces,'out':str(out)}
        watchdog=Timer(50,self.proc.kill)
        watchdog.start()
        try:
            self.proc.stdin.write(json.dumps(req)+'\n')
            self.proc.stdin.flush()
            data=self.proc.stdout.readline()
            if not data:
                raise RuntimeError('飞标渲染器超时或异常退出')
            result=json.loads(data)
        finally:
            watchdog.cancel()
        if not result['ok']:
            self.close()
            raise ValueError(result['error'])
        self.calls+=1
        self.count+=1
        with Image.open(out) as im:
            if im.mode!='RGBA' or im.size!=tuple(raster):
                raise ValueError('飞标画幅不符')
            return visible_box(im)

def locale_dependencies(locale):
    """Resolve only the selected language. Never search system fonts by name."""
    registry = ROOT/'vendor/long-video-resolve-fine-edit/assets/flying-titles/community.json'
    if not locale:
        return []
    files = json.loads((ROOT/'PACKAGE.json').read_bytes())['files']
    expected = files.get(registry.relative_to(ROOT).as_posix())
    if not expected and not registry.exists():
        return []
    if not registry.is_file() or sha(registry) != expected:
        raise ValueError('飞标语种登记文件校验失败')
    deps = json.loads(registry.read_bytes()).get(locale, {}).get('font_dependencies', [])
    for item in deps:
        digest = item['sha256']
        if not re.fullmatch('[a-z]{2,3}',locale) or not re.fullmatch('[0-9a-f]{64}',digest):
            raise ValueError('飞标字体标识无效')
        file = ROOT/'assets/title-fonts'/locale/(digest+'.ttf')
        if not file.is_file() or sha(file) != digest:
            raise ValueError(f"{locale} 飞标字体缺失或版本不符 {item['family']} {item['style']}，请用 --title-fonts 重新安装")
    return deps


@contextmanager
def active_titles(locale=None):
    # Scope the approved geometry and WASM renderer to the RC19 overlay pass.
    # Batch workers run in separate processes. Serialize same-process calls.
    import fine_title_headless as title
    import fine_overlay as overlay
    import fine_body_headless as fonts
    from fine_title_geometry import fixed_geometry
    dependencies = locale_dependencies(locale)
    raster = Raster(preflight())
    old_fit, old_matte = title.render_matte, overlay.render_matte
    old_fonts = fonts.prepare_render_faces

    def bind(required,supplied,directory,runtime,text,scope):
        if scope!='Title':
            return old_fonts(required,supplied,directory,runtime,text,scope)
        kwargs = {'title_locale':locale} if dependencies else {}
        refs,proof=old_fonts(required,{},directory,runtime,text,scope,**kwargs)
        if any(row['match_kind']!='exact-sha256' for row in proof.values()):
            raise ValueError('飞标字体与随包版本不符')
        return refs,proof
    def matte(runtime,directory,size,ass,output):
        if Path(output).name in ('target_course-layout.png','chinese_course-layout.png'):
            return raster.render(runtime,directory,size,ass,output)
        return old_matte(runtime,directory,size,ass,output)
    try:
        fonts.prepare_render_faces = bind
        title.render_matte = raster.render
        overlay.render_matte = matte
        with fixed_geometry(title, overlay):
            yield raster
    finally:
        title.render_matte, overlay.render_matte = old_fit, old_matte
        fonts.prepare_render_faces = old_fonts
        raster.close()


def portable_titles(build):
    @wraps(build)
    def wrapped(*args, **kwargs):
        profile = kwargs['profile'] if 'profile' in kwargs else args[4]
        with LOCK:
            if not profile.get('layout', {}).get('headless_rc19_layout'):
                return build(*args, **kwargs)
            with active_titles((profile.get('locale_pack') or {}).get('locale')) as raster:
                result = build(*args, **kwargs)
                if result.get('title_font_bindings') and not raster.count:
                    raise ValueError('动态飞标未使用固定渲染器')
                result['flying_titles_engine'] = {
                    'version': '1.1.0', 'sha256': ENGINE, 'renders': raster.count,
                    'layout_revision': 'rc19-dev17-uk-ref-badges',
                    'backend': '@ffmpeg/core 0.12.10 wasm', 'source': '544554c8'}
                return result
    return wrapped
