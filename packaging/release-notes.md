## 中文

- 新增用户级 Portal 持久授权守护服务 `uu-native-grant-guard.service`（`scripts/uu-native-grant-guard.py`），解决被控端采集中断、NVENC 显存分配失败或对端提前断开后需要回本机重新勾选一次「记住」授权的问题：`xdg-desktop-portal` 在 `SelectSources` / `SelectDevices` 阶段读取 `restore_token` 时会立即从 `PermissionStore` 删除持久授权，仅在 `Start` 成功后写回，且失败关闭会话时还会再删一次。守护进程仅跟踪属于 UUWay 的 `screencast`（屏幕共享）与 `remote-desktop`（远程输入与剪贴板）条目，在授权被删且宽限期内未被 Portal 重建时用原始 payload 逐字节复原，并在启动时对离线期间丢失的授权执行自愈。（[#30](https://github.com/GaryOAO/UUWay/issues/30)）
- 在 `probe-wayland-portal.py` 与 `native_text_portal.py` 中补充会话内兜底还原：在发起带 `restore_token` 的 Portal 请求前记录当前 `PermissionStore` 快照，若 `Start` 未完成即失败或超时，在会话关闭后按原样写回（未被用户显式撤销时生效）。
- 新增 `uuway grant` 子命令（`uuway grant status`、`uuway grant revoke [all|screen|text|<token-id>]`、`uuway grant guard on|off`）及 `uu-native-grant-guard.py --revoke`，支持显式撤销已记住的 Portal 持久授权（清理缓存、删除本地令牌文件与 `PermissionStore` 条目并写入防回填名单）或按需停用守护单元。

### 贡献者

感谢 @CelestNya 在 [#30](https://github.com/GaryOAO/UUWay/issues/30) 中定位 `xdg-desktop-portal` `PermissionStore` 持久令牌在失败路径上的双删根因，提供完整的 `Changed` 信号验证、宽限期防覆盖与撤销开关方案设计。

## English

- Add the user-level Portal grant preservation service `uu-native-grant-guard.service` (`scripts/uu-native-grant-guard.py`) so transient capture interruptions, NVENC allocation errors, or early peer disconnects no longer require re-authorizing "Remember" on the host. `xdg-desktop-portal` deletes persistent restore entries from `PermissionStore` as soon as `SelectSources` / `SelectDevices` consumes `restore_token`, writes them back only after `Start` succeeds, and deletes them a second time on failed session teardown. The guard tracks only UUWay-owned `screencast` and `remote-desktop` grants, restores deleted entries byte-for-byte after a short grace period unless recreated by the portal, and self-heals grants lost while the guard was offline. ([#30](https://github.com/GaryOAO/UUWay/issues/30))
- Add in-process fallback restoration in `probe-wayland-portal.py` and `native_text_portal.py`, snapshotting the `PermissionStore` entry before passing `restore_token` and restoring it after `Session.Close` when `Start` fails or times out (unless explicitly revoked).
- Add the `uuway grant` CLI subcommand (`uuway grant status`, `uuway grant revoke [all|screen|text|<token-id>]`, `uuway grant guard on|off`) and `uu-native-grant-guard.py --revoke` so users can revoke remembered Portal grants (clearing cache, local token files, and `PermissionStore` entries while recording a revocation blocklist) or disable the guard unit cleanly.

### Contributors

Thanks to @CelestNya for [#30](https://github.com/GaryOAO/UUWay/issues/30), identifying the `xdg-desktop-portal` `PermissionStore` double-delete root cause on failed capture sessions and providing thorough `Changed` signal measurements, grace-period design, and revocation semantics.
