# 部署说明

完整、面向人的一步步部署教程已经写在仓库根目录的 [`README.md`](../README.md) 中；请优先按根 README 操作。

本目录只保留设计相关补充：

- [`ARCHITECTURE.md`](ARCHITECTURE.md)：组件边界与消息流；
- [`SECURITY.md`](SECURITY.md)：敏感数据、权限与发布前检查。

快速命令索引：

```bash
# 启动服务
sudo systemctl enable --now weixin-group-bot wx-media-bridge
# 查看日志
journalctl -u weixin-group-bot -f
# 运行 root-exec（可选）
sudo bash /opt/wechat-agent/deploy/root-exec/install.sh
# 更新
cd /opt/wechat-agent && sudo -u wxbot git pull --ff-only
sudo systemctl restart weixin-group-bot wx-media-bridge
```
