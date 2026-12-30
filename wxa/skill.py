"""`wx install-skill` - put the wechat-archive skill where coding agents look for it.

Default: Claude Code (~/.claude), Codex (~/.codex), and Antigravity
(~/.gemini/config), whichever exist. Codex also reads ~/.agents/skills, so
installing there too would show the skill twice; use --agent agents only for
other tools that read that folder. The files are copies of the ones shipped in
this package, so they always match `wx`.
"""
import argparse
import json
from pathlib import Path

NAME = 'wechat-archive'
AGENTS = {
    'claude': '~/.claude/skills',
    'codex': '~/.codex/skills',
    'antigravity': '~/.gemini/config/skills',
    'agents': '~/.agents/skills',
}


def source():
    return Path(__file__).with_name('SKILL.md')


def targets(which, custom):
    if custom:
        return [Path(custom).expanduser()]
    default = {k: v for k, v in AGENTS.items() if k != 'agents'}
    chosen = default if which == 'all' else {which: AGENTS[which]}
    out = []
    for name, d in chosen.items():
        root = Path(d).expanduser()
        if which != 'all' or root.parent.exists():
            out.append(root / NAME)
    return out


def run(argv=None):
    ap = argparse.ArgumentParser(prog='wx install-skill', description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--agent', choices=['all', *AGENTS], default='all')
    ap.add_argument('--dir', help='install into this skills folder instead (…/wechat-archive)')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)
    text = source().read_text()
    ui = Path(__file__).with_name('agents') / 'openai.yaml'
    done = []
    for t in targets(args.agent, args.dir):
        t.mkdir(parents=True, exist_ok=True)
        (t / 'SKILL.md').write_text(text)
        if ui.exists():
            (t / 'agents').mkdir(exist_ok=True)
            (t / 'agents' / 'openai.yaml').write_text(ui.read_text())
        done.append(str(t / 'SKILL.md'))
    if args.json:
        print(json.dumps({'installed': done}))
    elif done:
        print('\n'.join('installed %s' % d for d in done))
    else:
        print('No agent folders found (~/.claude, ~/.codex, ~/.gemini/config). Use --dir <skills folder>.')
    return 0 if done else 1
