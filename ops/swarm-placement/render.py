"""Render the four label constraints to stdout without editing the input."""
import argparse
from pathlib import Path
import re
import sys

from placement import APPS, PIN, check, selector


def render(text):
    for name in APPS:
        start = text.index("\n  " + name + ":\n")
        end = re.search(r"(?m)^(?:  \S|\S)", text[start+1+len("  "+name+":\n"):])
        end = start+1+len("  "+name+":\n")+end.start() if end else len(text)
        section = text[start:end]
        matches = list(re.finditer(r'(?m)^      placement:\n        constraints:\n'
                                   r'          - "([^"\n]+)"\n(?!          - )', section))
        check(len(matches) == 1, "expected one constraint on " + name)
        m = matches[0]
        current = m.group(1)
        if current == selector(name):
            continue
        allowed = (bool(re.fullmatch(r"node\.hostname == [\w.-]+", current))
                   if name == "eureka" else current == PIN)
        check(allowed, "unexpected placement for " + name)
        text = text[:start+m.start(1)] + selector(name) + text[start+m.end(1):]
    return text


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("compose", type=Path)
    args = parser.parse_args()
    sys.stdout.write(render(args.compose.read_text()))
