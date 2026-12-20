"""Colab VM から届いた文字を、手元の端末を操作できない形にして書き出す。手元の WSL で動く。

VM のログや準備の出力には外部プログラムが書いた文字が混じるため、文字の色を変える SGR の並びと、
タブ・改行・行頭復帰だけを残し、ほかの制御文字と制御の並びを取り除く。
行頭復帰は進み具合のバーが同じ行を書き直すのに使う。

    ssh ... | python3 strip_controls.py
"""

import codecs
import os
import re
import signal

CONTROLS = re.compile(r"(\x1b\[[0-9;:]*m)|\x1b\[[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]?|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
UNFINISHED = re.compile(r"\x1b(?:\[[\x30-\x3f]*[\x20-\x2f]*)?\Z")
HOLD_MAX = 256


def strip_controls(text):
    return CONTROLS.sub(lambda m: m.group(1) or "", text)


def main():
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    rest = ""
    while True:
        chunk = os.read(0, 65536)
        text = rest + decoder.decode(chunk, final=not chunk)
        rest = ""
        if chunk:
            found = UNFINISHED.search(text, max(0, len(text) - HOLD_MAX))
            if found:
                text, rest = text[:found.start()], text[found.start():]
        data = strip_controls(text).encode("utf-8")
        while data:
            data = data[os.write(1, data):]
        if not chunk:
            return


if __name__ == "__main__":
    main()
