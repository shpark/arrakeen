# Who can open Arrakeen

Arrakeen shows what you and your agents wrote to each other, so it matters who can read it. This page explains the
token, and what still protects you without it.

## The token in short

The token is a long random password that Arrakeen makes for itself. There is no user name and no login form: whoever
has the token can read the dashboard and mark notices as done. Nobody can control a session with it.

You never type it. This command opens the page in your browser, with the token:

    python3 arrakeen.py open

And this one prints the address, to open it yourself:

    $ python3 arrakeen.py url
    http://127.0.0.1:8787/#token=Zk3…

## What happens, step by step

![The first part of the address asks Arrakeen for the page. The token stays in the browser; the page sends it when it asks for data, and gets your sessions.](figures/token-address.svg)

Grey: the token. It reaches Arrakeen only when the page asks for data.

1. **First start.** Arrakeen makes the token and keeps it in the file `token` in its state folder,
   `~/.local/state/arrakeen`. Only your user can read that file. Later starts use the same token.
2. **You open the address.** The browser asks the server for the page only. It never sends the part after `#`.
   The server hands out the page to anyone who asks, because it is an empty frame: the same file as on GitHub.
3. **The page takes the token** from the address, keeps it for this browser tab, and removes it from the address bar.
4. **The page asks for your sessions** and sends the token along, in a header: `Authorization: Bearer <token>`.
5. **The server compares it** with its file. If it is right, you see your sessions. If it is wrong or missing, the
   answer is error 401 and no data.

So if the page is empty, it usually has no token. The token belongs to one tab: a new tab with just
`http://127.0.0.1:8787` does not have it. Run `open` again, or open the whole address from `url`.

**How `open` hands over the token.** Everyone who uses the computer can see the arguments of a running command, so `open`
does not give the browser the token. It gives it a link with a random code, `http://127.0.0.1:8787/open/f7Q…`. The code is
in a file only you can read. The server accepts it once, within a minute, and sends the browser on to the address with
the token. After that the link leads to the page without a token.

`open desk` does the same for the Arrakeen on another computer. It makes one SSH connection with your own SSH settings,
gets a link from there, and checks that the port here leads there before it starts the browser. The connection stays
open for the page. While it does, programs on this computer can reach that Arrakeen, and still need the token.

**A new token:** stop the server, delete the file `token`, start again. Old addresses then stop working.

## The checks that are always there

![On your computer, the browser and tailscale serve reach Arrakeen. Your phone comes in through Tailscale. Another device on the Wi-Fi gets no answer.](figures/who-can-reach.svg)

An arrow is a request. The dashed one goes nowhere: Arrakeen does not listen on the Wi-Fi. The way from the phone exists
only after you turn on `tailscale serve`.

The checks need nothing from you, and `--no-token` does not turn them off.

| Check | What it stops |
| --- | --- |
| The server listens on `127.0.0.1` only | Other devices cannot connect, unless you pass the port on yourself |
| The name in the address must be known: `127.0.0.1`, `localhost`, or one from `--allow-host` | A website that points its own name at your computer |
| Requests that come from another website are refused | A website you visit that tries to use Arrakeen through your browser |

## With or without the token

With the token, someone must reach the server **and** have the token. With `serve --no-token`, reaching it is enough.

| Who | With the token | With `--no-token` |
| --- | --- | --- |
| Websites you visit | no | no |
| Other devices, port not passed on | no | no |
| Other devices, port passed on (Tailscale) | only with the token | **yes** |
| Other users of this computer | only with the token | **yes** |
| Programs that run as you | yes: they can read the token file, and the transcripts | yes |

`--no-token` is fine if you are the only user of the computer and trust every device that can reach the port. Keep
the token if you share the computer, or share it with other people on Tailscale.

## From your phone, with Tailscale

Tailscale connects your own devices and encrypts what they send to each other. `tailscale serve` takes requests from
those devices and passes them on to Arrakeen, which itself still listens on `127.0.0.1` only. `desk` stands for the
Tailscale name of your computer:

    sudo tailscale serve --bg --http=8787 127.0.0.1:8787
    python3 arrakeen.py serve --allow-host desk:8787 --no-token

Then open `http://desk:8787` on the phone. Without `--no-token`, the phone needs the token once per tab:

    python3 arrakeen.py url --host desk:8787 | qrencode -t ansiutf8

Scan the code with the phone, and show it to nobody. To end the access:

    sudo tailscale serve --http=8787 off

Do not use `tailscale funnel` for this: it opens the port to the whole internet.
