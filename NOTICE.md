# Third-party notices / 第三方说明

This repository is an integration layer around several open-source projects.
It does **not** bundle the WeChat desktop client, API credentials, or vendor
binaries.

- **dsh-superagent** (`superagent/`) — MIT License, Copyright (c) 2026 DeepSeek Harness Team.
  Our copy includes local WeChat-source changes; the original `superagent/LICENSE` is kept.
  Upstream/original project: <https://github.com/PzMNo1/PzMSuperAgentMaster>
  (based on DeepSeek Harness `dsh-superagent`).
- **weixin-runtime** — MIT License. Linux WeChat desktop (Selkies + Pelorus) and
  local history CLI/MCP (`wx-cli`): <https://github.com/PzMNo1/weixin-runtime>.
  It is a separate repository and is not copied here. The WeChat Linux client is
  distributed by Tencent and is not redistributed by this project; obtain and use
  it in compliance with its license.
- **PzMCiphertool** — the Ciphertool agent toolbox backend/frontend is maintained
  separately at <https://github.com/PzMNo1/PzMCiphertool>. The `ciphertool/`
  directory here contains our sandbox engineering-worker scripts and integration
  documentation. Check the upstream repository for its license and attribution.
- **DeepSeek Harness / DSH** and its plugins/packages are external dependencies
  installed via npm/pnpm; they are not redistributed in this repository.
- **DeepSeek API / AISenyu API / Ciphertool API** and other network services are
  used by configuration only; no API keys or account credentials are included.
- **imageio-ffmpeg / ffmpeg**, **cryptography**, **Pillow**, Node.js, Python, Java,
  Redis and other runtime dependencies are external and keep their own licenses.

The MIT license in the repository root applies to the code authored for this
project. Files copied from third-party projects keep their original licenses and
copyright notices (see their directories and `THIRD_PARTY` headers where present).
