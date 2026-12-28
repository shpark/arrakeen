"""Draws the figures of docs/ACCESS.md. Needs https://github.com/shpark/clean-figures:

    PYTHONPATH=PATH/TO/clean-figures/skills/clean-figures/scripts python3 docs/figures/access.py
"""
from pathlib import Path

from cleanfig import figure, main


@figure("token-address", "What happens to the two parts of the address",
        "The address has two parts. The browser uses the first part, http://127.0.0.1:8787/, to ask Arrakeen for the page. "
        "The second part, #token= and the token, stays in the browser, and the page takes it. "
        "The page then asks Arrakeen for data and sends the token along. Arrakeen answers with your sessions.", "")
def _(f):
    f.box(0, 0, 200, 34, "http://127.0.0.1:8787/")
    f.box(200, 0, 120, 34, "#token=Zk3…", cls="bar")
    f.line((65, 34), (65, 110), arrow="end")
    f.text(75, 77, "asks for the page", "start")
    f.line((320, 17), (430, 17), (430, 110), arrow="end")
    f.text(420, 77, "stays in the browser", "end")
    f.box(0, 110, 130, 64, "Arrakeen", "knows the token", name=True)
    f.box(370, 110, 120, 64, "Page", "in this tab", name=True)
    f.line((370, 128), (130, 128), arrow="end")
    f.text(250, 121, "asks for data, with the token")
    f.line((130, 156), (370, 156), arrow="end")
    f.text(250, 174, "your sessions")


@figure("who-can-reach", "Who can reach Arrakeen",
        "On your computer, the browser and tailscale serve can reach Arrakeen at 127.0.0.1:8787. Arrakeen reads the session files. "
        "Your phone reaches tailscale serve over Tailscale. Another device on the Wi-Fi gets no answer.", "")
def _(f):
    f.rect(190, 0, 310, 206)
    f.text(345, 20, "Your computer", cls="name")
    f.box(0, 40, 100, 44, "Device", "on the Wi-Fi")
    f.line((100, 62), (190, 62), cls="wave second", arrow="end")
    f.text(145, 54, "no answer")
    f.box(0, 140, 100, 44, "Your phone")
    f.line((100, 162), (205, 162), arrow="end")
    f.text(145, 154, "Tailscale")
    f.box(205, 40, 100, 44, "Browser")
    f.line((305, 55), (365, 55), arrow="end")
    f.box(205, 140, 100, 44, "tailscale", "serve")
    f.line((305, 162), (335, 162), (335, 85), (365, 85), arrow="end")
    f.box(365, 40, 120, 62, "Arrakeen", "127.0.0.1:8787", name=True)
    f.line((425, 102), (425, 140), arrow="end")
    f.text(433, 125, "reads", "start")
    f.box(365, 140, 120, 44, "Session files")


main(Path(__file__).parent)
