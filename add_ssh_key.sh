#!/bin/bash
set -euo pipefail

# =====================================================
# SSH 公钥部署 + 安全加固脚本
#
# 两阶段执行，防止把自己锁在门外:
#   阶段一(默认):  sudo ./add_ssh_key.sh
#       只安装公钥、开启公钥登录，不动密码登录
#   阶段二(加固):  在"新终端"确认公钥能成功登录后，再执行
#                  sudo DISABLE_PASSWORD=yes ./add_ssh_key.sh
#       禁用密码登录 / root 密码登录
# =====================================================

# ---- 1. 在此配置公钥(每行一个完整公钥) ----
PUBKEYS=(
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGb5qLL+txob4mVgaEq6fR1xXQQG3KT81cJpuYrVnO3w pengxp1996@hotmail.com"
    # 确认 ed25519 可登录后，建议移除 2048 位 RSA 旧密钥:
    # "ssh-rsa AAAA... root@host"
)

DISABLE_PASSWORD="${DISABLE_PASSWORD:-no}"
TARGET_USER="root"                 # 公钥安装到哪个用户
SSHD_MAIN="/etc/ssh/sshd_config"
SSHD_D="/etc/ssh/sshd_config.d"

# ---- 0. 前置检查 ----
[[ $EUID -eq 0 ]] || { echo "错误: 请以 root 运行 (sudo)"; exit 1; }
command -v ssh-keygen >/dev/null || { echo "错误: 缺少 openssh-clients/openssh-client"; exit 1; }

tmpfile=$(mktemp)
trap 'rm -f "$tmpfile"' EXIT

# ---- 2. 校验公钥格式，剔除无效行 ----
valid_keys=()
for key in "${PUBKEYS[@]}"; do
    [[ -n "$key" ]] || continue
    printf '%s\n' "$key" > "$tmpfile"
    if ssh-keygen -lf "$tmpfile" >/dev/null 2>&1; then
        valid_keys+=("$key")
    else
        echo "警告: 无效公钥已跳过: ${key:0:40}..."
    fi
done
(( ${#valid_keys[@]} > 0 )) || { echo "错误: 没有任何有效公钥"; exit 1; }

# ---- 3. 安装公钥 ----
homedir=$(getent passwd "$TARGET_USER" | cut -d: -f6)
mkdir -p "$homedir/.ssh"
install -m 700 -d "$homedir/.ssh"
install -m 600 /dev/null "$homedir/.ssh/authorized_keys"
chown -R "$TARGET_USER:$(id -gn "$TARGET_USER")" "$homedir/.ssh"
# SELinux 系统上恢复安全上下文 (非 SELinux 系统自动忽略)
command -v restorecon >/dev/null 2>&1 && restorecon -R "$homedir/.ssh" || true

for key in "${valid_keys[@]}"; do
    if ! grep -qxF "$key" "$homedir/.ssh/authorized_keys"; then
        printf '%s\n' "$key" >> "$homedir/.ssh/authorized_keys"
        echo "已添加密钥: ${key%% *} ${key:5:16}... (${key##* })"
    else
        echo "密钥已存在，跳过: ${key##* }"
    fi
done

# ---- 4. 写入 sshd 配置 ----
# 优先使用 drop-in (sshd_config.d/*.conf 在 Include 位置先读取，OpenSSH 首值生效，
# 可覆盖云镜像如 50-cloud-init.conf 写入的 PasswordAuthentication yes)
set_option() {  # set_option <file> <Key> <Value>
    local file="$1" key="$2" value="$3"
    if grep -Eq "^#?[[:space:]]*${key}[[:space:]]" "$file" 2>/dev/null; then
        sed -ri "s/^#?[[:space:]]*${key}[[:space:]].*/${key} ${value}/" "$file"
    else
        printf '%s %s\n' "$key" "$value" >> "$file"
    fi
}

apply_config() { # apply_config "Key value"...
    if [[ -d "$SSHD_D" ]] && grep -Eiq "^\s*Include\s+\S*sshd_config\.d" "$SSHD_MAIN" 2>/dev/null; then
        local conf="$SSHD_D/00-hardening.conf"
        touch "$conf"; chmod 600 "$conf"
        for kv in "$@"; do set_option "$conf" "${kv%% *}" "${kv#* }"; done
        echo "配置写入: $conf"
    else
        for kv in "$@"; do set_option "$SSHD_MAIN" "${kv%% *}" "${kv#* }"; done
        echo "配置写入: $SSHD_MAIN"
    fi
}

if [[ "$DISABLE_PASSWORD" == "yes" ]]; then
    # 阶段二: 禁用密码登录 (含 root 密码登录)
    apply_config \
        "PubkeyAuthentication yes" \
        "PasswordAuthentication no" \
        "PermitRootLogin prohibit-password" \
        "KbdInteractiveAuthentication no" \
        "ChallengeResponseAuthentication no"
else
    # 阶段一: 只确保公钥登录可用
    apply_config "PubkeyAuthentication yes"
fi

# ---- 5. 语法校验后再重启，避免 sshd 起不来把自己锁死 ----
SSHD_BIN="$(command -v sshd || echo /usr/sbin/sshd)"
"$SSHD_BIN" -t || { echo "错误: sshd 配置语法有误, 已放弃重启"; exit 1; }

if systemctl list-unit-files sshd.service >/dev/null 2>&1; then
    SSH_SERVICE="sshd"
else
    SSH_SERVICE="ssh"   # Debian/Ubuntu
fi
systemctl restart "$SSH_SERVICE"

# ---- 6. 生效确认 ----
echo "---- 当前生效配置 (sshd -T) ----"
"$SSHD_BIN" -T 2>/dev/null | grep -Ei '^(pubkeyauthentication|passwordauthentication|permitrootlogin|kbdinteractiveauthentication) '
echo "=========================================="
echo "完成。当前阶段: $([[ $DISABLE_PASSWORD == yes ]] && echo '已禁用密码登录' || echo '仅安装公钥(密码登录未禁用)')"
if [[ "$DISABLE_PASSWORD" != "yes" ]]; then
    echo "请先新开终端测试: ssh -i <私钥> ${TARGET_USER}@<服务器IP>"
    echo "确认成功后再执行: sudo DISABLE_PASSWORD=yes $0"
fi
echo "=========================================="
