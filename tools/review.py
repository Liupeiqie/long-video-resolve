"""Review a template-only PR without checking out or executing contributor code."""
from pathlib import Path
from template_schema import ROOT,BASE,check_pr
import argparse,subprocess,tempfile,sys,json,time

def run(*args):
    return subprocess.check_output(['git','-C',str(ROOT),*args],timeout=75).decode().strip()

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('number',type=int)
    ap.add_argument('--out',type=Path,required=True)
    ap.add_argument('--skill',type=Path,required=True)
    ap.add_argument('--title-fonts',action='append',type=Path,default=[])
    a=ap.parse_args()
    if a.number<1:raise ValueError('PR number')
    for i in range(3):
        try:
            run('fetch','--no-tags','https://github.com/pantoneray/long-video-resolve.git',
                '+refs/heads/main:refs/remotes/title-review/main',
                f'+refs/pull/{a.number}/head:refs/remotes/title-review/pr-{a.number}')
            break
        except subprocess.SubprocessError:
            print(json.dumps({'stage':'fetch','attempt':i+1,'pr':a.number}),file=sys.stderr)
            if i==2:raise
            time.sleep(2**i)
    base=run('rev-parse','refs/remotes/title-review/main')
    head=run('rev-parse',f'refs/remotes/title-review/pr-{a.number}')
    if base!=run('rev-parse','HEAD') or run('status','--porcelain'):
        raise SystemExit('请在干净、已同步 main 的维护仓库运行。')
    print('Review commit',head)
    check_pr(base,head)
    paths=run('diff','--no-renames','--name-only',base+'...'+head).splitlines()
    with tempfile.TemporaryDirectory() as tmp:
        for path in paths:
            file=Path(tmp)/path
            file.parent.mkdir(parents=True,exist_ok=True)
            file.write_bytes(subprocess.check_output(['git','-C',str(ROOT),'show',head+':'+path],timeout=25))
        subprocess.run([sys.executable,'-B',str(ROOT/'tools/titles.py'),'check',
                        str(file.parent/'template.json'),'--skill',str(a.skill),'--out',str(a.out),
                        *[arg for path in a.title_fonts for arg in ('--title-fonts',str(path))]],check=True)
    print('人工审阅',a.out/'overview.png','核对提交',head)

if __name__=='__main__':main()
