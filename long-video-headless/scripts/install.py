"""Install in a user-selected virtual environment and check actual local tools."""
import argparse
from pathlib import Path
import os
import subprocess
import sys
import venv


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--venv',type=Path,required=True);p.add_argument('--wheelhouse',type=Path)
    a=p.parse_args();root=Path(__file__).resolve().parent.parent;env=a.venv.resolve()
    if sys.version_info<(3,10):raise SystemExit('Python >=3.10 required')
    if not (env/'pyvenv.cfg').is_file():venv.EnvBuilder(with_pip=True).create(env)
    interpreter=env/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
    args=[str(interpreter),'-m','pip','install','-r',str(root/'requirements.lock.txt')]
    if a.wheelhouse:args+=['--no-index','--find-links',str(a.wheelhouse.resolve(strict=True))]
    subprocess.run(args,check=True)
    subprocess.run([str(interpreter),str(root/'scripts/environment_check.py')],check=True)
    print(f'Use this interpreter with the skill: {interpreter}')


if __name__=='__main__':main()
