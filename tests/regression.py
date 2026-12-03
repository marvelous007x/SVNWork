from pathlib import Path
import os
import runpy
import subprocess
import tempfile
import time
import tkinter as tk
from tkinter import messagebox
from unittest.mock import patch
from xml.etree import ElementTree as ET



def run(appdir, base):
    m = runpy.run_path(str(appdir/'svn_commit.pyw'))
    g = m['commit'].__globals__
    svn = m['svn']
    repo = base/'repository'
    wc = base/'work copy'
    url = repo.as_uri()
    subprocess.run(['svnadmin','create',repo],check=True)
    svn(base,'checkout',url,str(wc))
    cfg=base/'config'
    cfg.mkdir()
    (cfg/'config').write_text('[miscellany]\nglobal-ignores = *.local\n')
    def configured(root,*args): return svn(root,'--config-dir',str(cfg),*args)
    g['svn']=configured
    for p in ['A/a.json','B/a.json','B/delete.txt','tree/child','B/locked.txt']:
        f=wc/p
        f.parent.mkdir(exist_ok=True)
        f.write_text('original')
    configured(wc,'add','--no-ignore','A','B','tree')
    configured(wc,'commit','-m','baseline','.')
    configured(wc,'update','.')
    configured(wc,'propset','svn:ignore','*.generated','B')
    configured(wc,'propset','svn:global-ignores','*.inherited','.')
    for p in ['test.local','B/tmp.generated','B/tmp.inherited','B/keep.log','B/x.log','new @file.txt']:
        (wc/p).write_text('testing')
    for p in ['A/a.json','B/a.json','B/locked.txt']: (wc/p).write_text('working edits')
    configured(wc,'changelist','ignore-on-commit','B/locked.txt')
    configured(wc,'delete','B/delete.txt','tree')
    root,rules=m['project'](wc/'A')
    assert root==wc and rules==wc/'.svnignore'
    patterns='/A/a.json\n**/*.log\n!B/keep.log\n!.svnignore\n'
    m['save_rules'](rules,patterns)
    def rows(): return m['changes'](wc,m['compile_rules'](m['rules_text'](rules)))
    r=rows()
    for p in ['A/a.json','test.local','B/tmp.generated','B/tmp.inherited','B/x.log','.svnignore','tree/child']: assert p not in r,p
    assert not r['tree'].enabled and not r['B/locked.txt'].default and r['B/delete.txt'].enabled
    print('PASS filters, old/new working-copy paths, props, deletion safety, changelist')
    app=tk.Tk()
    notes=[]; errors=[]
    messagebox.showinfo=lambda *args,**kw:notes.append(args)
    messagebox.showerror=lambda *args,**kw:errors.append(args)
    win=m['Window'](app,wc,rules)
    def finish():
        limit=time.monotonic()+15
        while win.busy and time.monotonic()<limit:
            app.update();time.sleep(.015)
        app.update()
        assert not win.busy
    finish()
    win.select_group('unversioned')
    assert win.checked=={'new @file.txt','B/keep.log'},win.checked
    win.show_new.set(False);win.render_rows()
    assert not win.checked
    win.show_new.set(True);win.render_rows()
    with patch.object(win.tree,'set',wraps=win.tree.set) as writes:
        win.toggle('B/a.json')
        assert writes.call_count==1
    win.select_group('none')
    for p in ['.','B','B/a.json','B/delete.txt','new @file.txt']:win.toggle(p)
    win.log.insert('1.0','first change set');app.update()
    assert win.ok.instate(['!disabled'])
    # Rule update after selection must reject the entire submission.
    m['save_rules'](rules,patterns+'B/a.json\n')
    win.submit()
    assert str(win.log.cget('state'))=='disabled' and win.visibility.instate(['disabled'])
    finish()
    assert errors and win.log.get('1.0','end-1c')=='first change set' and 'B/a.json' not in win.rows
    assert configured(wc,'cat',url+'/B/a.json')==b'original'
    m['save_rules'](rules,patterns);win.refresh();finish()
    assert 'B/a.json' in win.checked
    win.submit_shortcut(None);finish()
    assert notes and not win.log.get('1.0','end-1c')
    assert configured(wc,'cat',url+'/A/a.json')==b'original'
    assert configured(wc,'cat',url+'/B/a.json')==b'working edits'
    assert configured(wc,'cat',url+'/B/locked.txt')==b'original'
    assert b'delete.txt' not in configured(wc,'list',url+'/B')
    assert b'.svnignore' not in configured(wc,'list',url)
    assert (wc/'A/a.json').read_text()=='working edits'
    with patch.dict(g,rules_text=lambda _:(_ for _ in ()).throw(PermissionError('test'))):
        win.edit()
    assert app.grab_current() is None and errors[-1][0]=='读取 .svnignore 失败'
    win.close()
    print('PASS GUI groups, stale selection, failure/retry, repository payload, editor error handling')
    # Create enough paths to take the targets-file branch for both add and commit.
    names=[f'file {i:03d} '+'a'*95+' @测试.txt' for i in range(270)]
    for p in names:(wc/p).write_bytes(b'test')
    r=rows()
    calls=[]
    def svn_spy(root,*args):
        calls.append(args)
        return configured(root,*args)
    with patch.dict(g,svn=svn_spy):
        m['commit'](wc,rules,[r[p] for p in names],'batch')
    for cmd in ['add','commit']:
        ops=[c for c in calls if c[0]==cmd]
        assert len(ops)==1 and '--targets' in ops[0]
    listed=ET.fromstring(configured(wc,'list','--xml',url))
    assert set(names)<={e.text for e in listed.findall('.//entry/name')}
    print('PASS 270 actual paths, Unicode/space/@, batch add and commit')
    # Make an actual server hook reject a commit, then retry the already-added file.
    hook=repo/'hooks'/'pre-commit.bat'
    hook.write_text('@echo off\nexit /b 1\n')
    (wc/'retry.txt').write_text('retry')
    try:m['commit'](wc,rules,[rows()['retry.txt']],'reject')
    except RuntimeError:pass
    else:raise AssertionError('hook rejection expected')
    assert rows()['retry.txt'].state=='added'
    hook.unlink()
    m['commit'](wc,rules,[rows()['retry.txt']],'retry')
    assert configured(wc,'cat',url+'/retry.txt')==b'retry'
    print('PASS server-rejected commit retries without duplicate add')


if __name__ == "__main__":
    appdir = Path(__file__).resolve().parents[1]
    scratch = appdir / ".temp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="svn-regression-", dir=scratch) as folder:
        os.environ["TEMP"] = os.environ["TMP"] = folder
        tempfile.tempdir = folder
        run(appdir, Path(folder))
