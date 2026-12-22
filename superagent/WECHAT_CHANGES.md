# WeChat-related changes in this snapshot

This directory is a snapshot of the DSH superagent fork with local modifications
for WeChat. Compared with the upstream MIT project it adds/fixes:

- WeChat (iLink) Source (`src/sources/wechat.ts`), WeChat media helpers
  (`src/sources/wechat-media.ts`), old-agent reverse call, and WeChat file-queue
  Source (`src/sources/wechatmq.ts`);
- `wechat` reply/notification routing fixes in `src/core/replies.ts` and the
  send-message response validation;
- executor background/DSH reconciliation changes;
- tests updated for the WeChat features (`tests/wechat-*.spec.ts`, etc.).

No API credentials, WeChat login state, chat histories, or real user/group IDs
are included; configure credentials via local files (see `SETUP.md` and
`src/sources/wechat.ts` stateFile config).
