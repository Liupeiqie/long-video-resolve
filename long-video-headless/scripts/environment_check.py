"""Check this installation without contacting an editing application or model service."""
import argparse
from importlib.metadata import version
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--output',type=Path);a=p.parse_args()
    modules={'numpy':'numpy','scenedetect':'scenedetect','faster_whisper':'faster-whisper',
             'opentimelineio':'OpenTimelineIO'}
    report={'python':sys.executable,'python_version':sys.version.split()[0],'modules':{},'tools':{}}
    for module,dist in modules.items():
        report['modules'][module]=version(dist) if importlib.util.find_spec(module) else None
    _scripts_dir=str(Path(__file__).resolve().parent)
    if _scripts_dir not in sys.path:
        sys.path.insert(0,_scripts_dir)
    try:
        import ffmpeg_env
        _ff_info=ffmpeg_env.ffmpeg_resolution_info()
    except Exception:
        ffmpeg_env=None
        _ff_info={'ffmpeg':shutil.which('ffmpeg'),'ffprobe':shutil.which('ffprobe'),'dylib_fallback_dirs':[],'dylib_env_var':None,'healed_by_dylib_fallback':False}
    for tool in ('ffmpeg','ffprobe'):
        path=_ff_info.get(tool) or shutil.which(tool);report['tools'][tool]={'path':path,'version':None}
        if path:
            _run_env=ffmpeg_env.ffmpeg_subprocess_env(bin_path=path) if ffmpeg_env else None
            result=subprocess.run([path,'-version'],capture_output=True,text=True,timeout=20,env=_run_env)
            report['tools'][tool]['version']=result.stdout.splitlines()[0] if result.returncode==0 else None
    ffmpeg=report['tools']['ffmpeg']['path'];encoders=[]
    if ffmpeg:
        _run_env=ffmpeg_env.ffmpeg_subprocess_env(bin_path=ffmpeg) if ffmpeg_env else None
        result=subprocess.run([ffmpeg,'-hide_banner','-encoders'],capture_output=True,text=True,timeout=20,env=_run_env)
        encoders=[name for name in ('libx264','libx265','prores_ks','aac') if name in result.stdout]
    report['encoders']=encoders
    _dylib_dirs=list(_ff_info.get('dylib_fallback_dirs') or [])
    _dylib_var=_ff_info.get('dylib_env_var')
    report['dylib_fallback_dirs']=_dylib_dirs
    report['healed_by_dylib_fallback']=bool(_ff_info.get('healed_by_dylib_fallback'))
    report['recommended_env']=({_dylib_var:os.pathsep.join(_dylib_dirs)} if (_dylib_var and _dylib_dirs) else {})
    report['ready']=sys.version_info >= (3,10) and all(report['modules'].values()) and all(x['version'] for x in report['tools'].values()) and len(encoders)==4
    if a.output:a.output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False));return 0 if report['ready'] else 1


if __name__=='__main__':sys.exit(main())
