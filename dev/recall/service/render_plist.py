"""Fill the hermes-recall launch agent template (install.sh; spec Task 6).

    python -I render_plist.py <template> <out | -> NAME=value ...

Every ``@NAME@`` inside a string of the parsed plist is replaced by its value, structurally (plistlib
load, walk, dump), so a value can never break the XML. An unknown or unfilled placeholder is an error.
``-`` prints the plist instead of writing it.
"""

import plistlib
import re
import sys

PLACEHOLDER = re.compile(r"@([A-Z_]+)@")


def fill(node, values):
    if isinstance(node, dict):
        return {key: fill(value, values) for key, value in node.items()}
    if isinstance(node, list):
        return [fill(value, values) for value in node]
    if isinstance(node, str):
        return PLACEHOLDER.sub(lambda m: values[m.group(1)], node)
    return node


def main(argv):
    template, out, pairs = argv[0], argv[1], argv[2:]
    values = dict(pair.split("=", 1) for pair in pairs)
    with open(template, "rb") as fh:
        filled = fill(plistlib.load(fh), values)
    data = plistlib.dumps(filled)
    if out == "-":
        sys.stdout.write(data.decode("utf-8"))
    else:
        with open(out, "wb") as fh:
            fh.write(data)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyError as exc:
        sys.exit("render_plist.py: no value for placeholder @%s@" % exc.args[0])
