# Stability checks

The stability workflow runs on pushes, pull requests and manual dispatches on
Python 3.12 and 3.13. It does not update the branch or deploy the bot.

For local use, install Python, Git, Node.js 24, FFmpeg and FFprobe. In a fresh
virtual environment, run from the repository root:

```bash
python -m pip install -r requirements-test.txt
python -m compileall -q bot web tests myjd sabnzbdapi plugins *.py
python -m ruff check --select F821,F822,F823 .
python -m pytest -q
node tests/test_selector_ui.js
```

The separate test dependencies are for offline checks, not installed by the
production Dockerfile. Keep the regex version in sync with requirements.txt.
The undefined-name check targets F821, F822 and F823; broader formatting and
unused-import cleanup are separate work.

The regression suite uses local files, test media, mock engines, isolated
Telegram/MongoDB substitutes and in-process HTTP requests. It needs no real
credentials. The web admin tests assert both authentication outcomes and
whether requests are forwarded to the correct mock upstream.

Passing these checks is necessary for a stable release. Live canary tests of
Telegram, MongoDB, both torrent engines, resource usage and Heroku restart
recovery are still needed. GitHub branch protection can make the workflow
required before merging.
