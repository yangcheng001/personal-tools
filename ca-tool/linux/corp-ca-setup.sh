#!/usr/bin/env bash
# ============================================================================
# corp-ca-setup.sh — 企业根证书一键安装 / 卸载（Linux）
#
# 系统模式（需 root）做三件事：
#   1. 把公司根证书加入系统信任库（Debian/Ubuntu、RHEL/CentOS/Rocky、SUSE）
#   2. 生成合并 CA bundle（系统 CA + 企业 CA），写入 /etc/profile.d/corp-ca.sh
#   3. 在目标用户 ~/.bashrc 中加入加载片段
#
# 用户模式（无需 root）：
#   只在 $HOME/.corp-ca 下生成 bundle，并写入当前用户 ~/.bashrc / ~/.wgetrc
#
# 权限自动识别：用 sudo/root 运行 → 系统模式；普通用户直接运行 → 用户模式
#
# 可选：导入 Java cacerts；安装后用 curl 验证指定 HTTPS 地址
#
# 用法（用 bash 调用，无需先 chmod；./ 方式需先 chmod +x 本脚本）：
#   bash corp-ca-setup.sh [证书路径]
#   sudo bash corp-ca-setup.sh --user alice --java
#   sudo bash corp-ca-setup.sh --test-url https://modelscope.cn
#   sudo bash corp-ca-setup.sh --uninstall
#   bash corp-ca-setup.sh                # 非 root 自动用户模式
#   bash corp-ca-setup.sh --user-mode    # 强制用户模式
#   bash corp-ca-setup.sh --dry-run      # 只预览
#
# 证书路径省略时，使用脚本所在目录下唯一的 .pem / .crt 文件
#
# 选项：
#   -u, --user NAME     同时写入该用户 ~/.bashrc（默认 SUDO_USER，否则 root）
#   -m, --user-mode     强制用户级安装，不碰系统目录（默认按权限自动选择）
#   -j, --java          导入 JDK cacerts（探测 JAVA_HOME 或 /usr/lib/jvm）
#   -t, --test-url URL  安装完成后用 curl 验证 TLS
#   -U, --uninstall     卸载本脚本做过的全部更改
#   -n, --dry-run       只打印将执行的动作
#   -h, --help          显示帮助
# ============================================================================

# 本脚本使用 bash 特性（[[ ]]、数组、BASH_SOURCE），用 sh/dash 执行会失败
if [ -z "${BASH_VERSION:-}" ]; then
  printf '错误：请用 bash 执行本脚本，例如：bash %s [选项]\n' "$0" >&2
  exit 1
fi

set -euo pipefail

BUNDLE_DIR=/etc/ssl/corp-ca
BUNDLE_FILE=$BUNDLE_DIR/bundle.pem
CORP_PEM=$BUNDLE_DIR/corp-ca.pem
ANCHOR_LIST=$BUNDLE_DIR/anchors.list
PROFILE_FILE=/etc/profile.d/corp-ca.sh
BLOCK_BEGIN='# >>> corp-ca (managed by corp-ca-setup.sh) >>>'
BLOCK_END='# <<< corp-ca (managed by corp-ca-setup.sh) <<<'
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

CERT_SRC=''
TARGET_USER=''
USER_MODE=0
ENABLE_JAVA=0
DO_UNINSTALL=0
DRY_RUN=0
TEST_URL=''
WORK_DIR=''
ANCHOR_DIR=''
REFRESH_CMD=()

info() { printf '[INFO]  %s\n' "$*"; }
warn() { printf '[WARN]  %s\n' "$*" >&2; }
die()  { printf '[ERROR] %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
corp-ca-setup.sh — 企业根证书一键安装 / 卸载

用法（用 bash 调用，无需先 chmod +x）：
  bash corp-ca-setup.sh [证书路径]
  sudo bash corp-ca-setup.sh --user alice --java
  sudo bash corp-ca-setup.sh --test-url https://modelscope.cn
  sudo bash corp-ca-setup.sh --uninstall
  bash corp-ca-setup.sh                # 非 root 自动用户模式
  bash corp-ca-setup.sh --user-mode    # 强制用户模式
  bash corp-ca-setup.sh --dry-run

若已 chmod +x，也可用 ./corp-ca-setup.sh 直接执行。

证书路径可省略：省略时使用脚本所在目录下的 .pem / .crt 文件
（必须恰好一个，否则提示显式指定）。

权限：root / sudo 运行时为系统模式；普通用户运行时自动切换为用户模式。

选项：
  -u, --user NAME     同时写入该用户 ~/.bashrc（默认 SUDO_USER，否则 root）
  -m, --user-mode     强制用户级安装，只写 $HOME，不碰系统目录
  -j, --java          导入 JDK cacerts（探测 JAVA_HOME 或 /usr/lib/jvm）
  -t, --test-url URL  安装后用 curl 验证 TLS
  -U, --uninstall     卸载本脚本的改动
  -n, --dry-run       只预览，不修改系统
  -h, --help          显示帮助
EOF
}

resolve_default_cert() {
  local f candidates=()
  for f in "$SCRIPT_DIR"/*.pem "$SCRIPT_DIR"/*.crt; do
    if [[ -f $f ]]; then
      candidates+=("$f")
    fi
  done
  case ${#candidates[@]} in
    0)
      die "未指定证书路径，且脚本目录（$SCRIPT_DIR）下没有 .pem / .crt 文件"
      ;;
    1)
      CERT_SRC=${candidates[0]}
      info "未指定证书，使用脚本目录下的：$CERT_SRC"
      ;;
    *)
      die "脚本目录下有多个证书文件，请显式指定：$(printf ' %s' "${candidates[@]}")"
      ;;
  esac
}

# 执行命令；dry-run 时只打印
run() {
  if (( DRY_RUN )); then
    printf '[DRY]   '
    printf '%q ' "$@"
    printf '\n'
  else
    "$@"
  fi
}

# 从 stdin 原子写入文件
put_file() {
  local dest=$1 mode=${2:-0644}
  if (( DRY_RUN )); then
    printf '[DRY]   write %s\n' "$dest"
    cat >/dev/null
    return 0
  fi
  mkdir -p "$(dirname "$dest")"
  cat >"$dest.tmp.$$"
  chmod "$mode" "$dest.tmp.$$"
  mv -f "$dest.tmp.$$" "$dest"
}

parse_args() {
  while (( $# > 0 )); do
    case $1 in
      -u|--user)
        [[ $# -ge 2 ]] || die "--user 缺少参数"
        TARGET_USER=$2
        shift 2
        ;;
      -m|--user-mode)
        USER_MODE=1
        shift
        ;;
      -j|--java)
        ENABLE_JAVA=1
        shift
        ;;
      -t|--test-url)
        [[ $# -ge 2 ]] || die "--test-url 缺少参数"
        TEST_URL=$2
        shift 2
        ;;
      -U|--uninstall)
        DO_UNINSTALL=1
        shift
        ;;
      -n|--dry-run)
        DRY_RUN=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      --)
        shift
        break
        ;;
      -*)
        die "未知选项：$1（用 --help 查看用法）"
        ;;
      *)
        [[ -z $CERT_SRC ]] || die "只接受一个证书文件"
        CERT_SRC=$1
        shift
        ;;
    esac
  done
}

detect_family() {
  if [[ -d /etc/pki/trust/anchors ]]; then
    printf 'suse\n'
  elif command -v update-ca-certificates >/dev/null 2>&1; then
    printf 'debian\n'
  elif command -v update-ca-trust >/dev/null 2>&1; then
    printf 'rhel\n'
  else
    printf 'unknown\n'
  fi
}

setup_backend() {
  case $(detect_family) in
    debian)
      ANCHOR_DIR=/usr/local/share/ca-certificates
      REFRESH_CMD=(update-ca-certificates)
      ;;
    rhel)
      ANCHOR_DIR=/etc/pki/ca-trust/source/anchors
      REFRESH_CMD=(update-ca-trust extract)
      ;;
    suse)
      ANCHOR_DIR=/etc/pki/trust/anchors
      REFRESH_CMD=(update-ca-certificates)
      ;;
    *)
      die "无法识别当前发行版的证书管理方式（需要 update-ca-certificates 或 update-ca-trust）"
      ;;
  esac
}

detect_sys_bundle() {
  local f
  for f in /etc/ssl/certs/ca-certificates.crt \
           /etc/pki/tls/certs/ca-bundle.crt \
           /etc/ssl/ca-bundle.pem; do
    if [[ -f $f ]]; then
      printf '%s\n' "$f"
      return 0
    fi
  done
  return 1
}

user_home() {
  local u=$1 h=''
  if command -v getent >/dev/null 2>&1; then
    h=$(getent passwd "$u" | cut -d: -f6) || true
  fi
  if [[ -z $h ]]; then
    h=$(eval printf '%s' "~$u") || true
  fi
  if [[ -z $h || ! -d $h ]]; then
    die "无法找到用户 $u 的家目录"
  fi
  printf '%s\n' "$h"
}

# 拆分 PEM 文件中的多张证书，输出证书数量
prepare_certs() {
  local src=$1 dir=$2 count
  mkdir -p "$dir"
  tr -d '\r' <"$src" >"$dir/input.pem"
  if ! grep -q -- '-----BEGIN CERTIFICATE-----' "$dir/input.pem"; then
    die "文件里没有 PEM 证书：$src"
  fi
  count=$(awk -v dir="$dir" '
    /-----BEGIN CERTIFICATE-----/ {
      n++
      out = sprintf("%s/cert-%02d.pem", dir, n)
      inblock = 1
    }
    inblock { print > out }
    /-----END CERTIFICATE-----/ {
      inblock = 0
      close(out)
    }
    END { print n + 0 }
  ' "$dir/input.pem")
  printf '%s\n' "$count"
}

validate_certs() {
  local dir=$1 count=$2 i f subj iss dates
  for (( i = 1; i <= count; i++ )); do
    f=$(printf '%s/cert-%02d.pem' "$dir" "$i")
    if ! openssl x509 -in "$f" -noout >/dev/null 2>&1; then
      die "第 $i 段不是有效的 X.509 证书"
    fi
    subj=$(openssl x509 -in "$f" -noout -subject -nameopt RFC2253 | sed 's/^subject=//')
    iss=$(openssl x509 -in "$f" -noout -issuer  -nameopt RFC2253 | sed 's/^issuer=//')
    dates=$(openssl x509 -in "$f" -noout -dates | tr '\n' ' ')
    info "证书 #$i: $subj"
    info "  issuer: $iss"
    info "  $dates"
    if ! openssl x509 -in "$f" -noout -text | grep -q 'CA:TRUE'; then
      warn "证书 #$i 的 BasicConstraints 不含 CA:TRUE，作为根证书可能不生效"
    fi
    if ! openssl x509 -in "$f" -noout -checkend 0 >/dev/null 2>&1; then
      warn "证书 #$i 已过期"
    fi
    if [[ $subj == "$iss" ]]; then
      info "  （自签名根证书）"
    fi
  done
}

remove_previous_anchors() {
  local f
  if [[ ! -f $ANCHOR_LIST ]]; then
    return 0
  fi
  while IFS= read -r f; do
    if [[ -n $f ]]; then
      run rm -f -- "$f"
    fi
  done <"$ANCHOR_LIST"
  run rm -f -- "$ANCHOR_LIST"
}

install_anchors() {
  local dir=$1 count=$2 i src dest list_tmp
  list_tmp=$ANCHOR_LIST.tmp
  run mkdir -p "$ANCHOR_DIR"
  run mkdir -p "$BUNDLE_DIR"
  for (( i = 1; i <= count; i++ )); do
    src=$(printf '%s/cert-%02d.pem' "$dir" "$i")
    dest=$ANCHOR_DIR/corp-ca-$(printf '%02d' "$i").crt
    run install -m 0644 "$src" "$dest"
    if (( ! DRY_RUN )); then
      printf '%s\n' "$dest" >>"$list_tmp"
    fi
  done
  if (( ! DRY_RUN )); then
    mv -f "$list_tmp" "$ANCHOR_LIST"
  fi
}

refresh_trust() {
  run "${REFRESH_CMD[@]}"
}

build_bundles() {
  local dir=$1 count=$2 i sys_bundle
  for (( i = 1; i <= count; i++ )); do
    cat "$(printf '%s/cert-%02d.pem' "$dir" "$i")"
  done | put_file "$CORP_PEM"

  sys_bundle=$(detect_sys_bundle) || die "找不到系统 CA bundle 文件"
  {
    cat "$sys_bundle"
    cat "$dir"/cert-*.pem
  } | put_file "$BUNDLE_FILE"
}

write_profile_file() {
  cat <<EOF | put_file "$PROFILE_FILE"
# 由 corp-ca-setup.sh 自动生成；重新运行脚本会覆盖本文件
# 统一让各语言 / 工具使用包含企业根证书的合并 bundle
export SSL_CERT_FILE=$BUNDLE_FILE
export REQUESTS_CA_BUNDLE=\$SSL_CERT_FILE
export CURL_CA_BUNDLE=\$SSL_CERT_FILE
export PIP_CERT=\$SSL_CERT_FILE
export GIT_SSL_CAINFO=\$SSL_CERT_FILE
export AWS_CA_BUNDLE=\$SSL_CERT_FILE
export npm_config_cafile=\$SSL_CERT_FILE
export NODE_EXTRA_CA_CERTS=$CORP_PEM
export DENO_CERT=$CORP_PEM
EOF
}

strip_managed_block() {
  local file=$1
  awk -v b="$BLOCK_BEGIN" -v e="$BLOCK_END" '
    $0 == b { skip = 1; next }
    $0 == e { skip = 0; next }
    !skip   { print }
  ' "$file"
}

ensure_bashrc_block() {
  local user=$1 home rc tmp
  home=$(user_home "$user")
  rc=$home/.bashrc
  if (( DRY_RUN )); then
    printf '[DRY]   update %s\n' "$rc"
    return 0
  fi
  if [[ ! -f $rc ]]; then
    touch "$rc"
    if ! chown "$user": "$rc" 2>/dev/null; then
      warn "无法把 $rc 的属主改为 $user，文件仍可读，但用户可能无法编辑"
    fi
  fi
  tmp=$(mktemp)
  if grep -qF "$BLOCK_BEGIN" "$rc"; then
    strip_managed_block "$rc" >"$tmp"
  else
    cat "$rc" >"$tmp"
  fi
  {
    printf '\n%s\n' "$BLOCK_BEGIN"
    printf 'if [ -r %s ]; then . %s; fi\n' "$PROFILE_FILE" "$PROFILE_FILE"
    printf '%s\n' "$BLOCK_END"
  } >>"$tmp"
  chmod --reference="$rc" "$tmp" 2>/dev/null || chmod 0644 "$tmp"
  mv -f "$tmp" "$rc"
  if ! chown "$user": "$rc" 2>/dev/null; then
    warn "无法把 $rc 的属主改为 $user，文件仍可读，但用户可能无法编辑"
  fi
}

java_home() {
  local d
  if [[ -n ${JAVA_HOME:-} && -x ${JAVA_HOME:-}/bin/keytool ]]; then
    printf '%s\n' "$JAVA_HOME"
    return 0
  fi
  for d in /usr/lib/jvm/*; do
    if [[ -x $d/bin/keytool && -f $d/lib/security/cacerts ]]; then
      printf '%s\n' "$d"
      return 0
    fi
  done
  return 1
}

import_java_certs() {
  local dir=$1 count=$2 home cacerts i f
  if (( ENABLE_JAVA == 0 )); then
    return 0
  fi
  if ! home=$(java_home); then
    warn "未找到可用 JDK，跳过 Java 导入"
    return 0
  fi
  cacerts=$home/lib/security/cacerts
  info "导入 Java 信任库：$cacerts"
  for (( i = 1; i <= count; i++ )); do
    f=$(printf '%s/cert-%02d.pem' "$dir" "$i")
    if (( DRY_RUN )); then
      printf '[DRY]   keytool -importcert -alias corp-ca-%02d -keystore %s\n' "$i" "$cacerts"
    elif keytool -importcert -noprompt -alias "corp-ca-$i" -file "$f" \
         -keystore "$cacerts" -storepass changeit >/dev/null 2>&1; then
      info "  已导入 alias corp-ca-$i"
    else
      warn "  导入 alias corp-ca-$i 失败（可能已存在或 cacerts 不可写），可手动处理"
    fi
  done
}

remove_java_certs() {
  local home cacerts i
  if ! home=$(java_home); then
    return 0
  fi
  cacerts=$home/lib/security/cacerts
  for (( i = 1; i <= 9; i++ )); do
    if (( DRY_RUN )); then
      printf '[DRY]   keytool -delete -alias corp-ca-%d（不存在则忽略）\n' "$i"
    else
      keytool -delete -alias "corp-ca-$i" -keystore "$cacerts" -storepass changeit >/dev/null 2>&1 || true
    fi
  done
}

verify_bundles() {
  local dir=$1 count=$2 i f
  if (( DRY_RUN )); then
    return 0
  fi
  for (( i = 1; i <= count; i++ )); do
    f=$(printf '%s/cert-%02d.pem' "$dir" "$i")
    if openssl verify -CAfile "$BUNDLE_FILE" "$f" >/dev/null 2>&1; then
      info "证书 #$i 与合并 bundle 校验通过"
    else
      warn "证书 #$i 未能在合并 bundle 中验证（若提供的是中间证书，请向 IT 索取根证书）"
    fi
  done
}

test_url() {
  if [[ -z $TEST_URL ]]; then
    info "证书生效检查：未指定验证地址，已跳过（可用 --test-url 指定一个 https 地址）"
    return 0
  fi
  if (( DRY_RUN )); then
    printf '[DRY]   curl %s\n' "$TEST_URL"
    return 0
  fi
  local errtmp code rc msg curl_cmd
  errtmp=$(mktemp)
  info "证书生效检查：$TEST_URL"

  # 把地址和 bundle 路径直接写进子 shell 的命令：sudo 默认清空环境变量，
  # `CACERT=... sudo -u ...` 的写法在进入 sudo 后变量就丢了。
  curl_cmd=$(printf 'curl -sS --connect-timeout 6 --max-time 15 -o /dev/null -w "%%{http_code}" --cacert %q %q' \
             "$BUNDLE_FILE" "$TEST_URL")

  # 内网服务器一般没有直连外网/DNS，真正能用的是 ~/.bashrc 里配的代理，
  # 而系统级安装时脚本以 root 运行，拿到的是 root 的空环境。
  # 所以优先切到目标用户的交互式 shell 检查（-i 才能越过 Debian/Ubuntu
  # .bashrc 对非交互 shell 的提前 return），连不上再回退到直连 / 登录 shell。
  check_in_user_shell() {
    local flag=$1
    if [[ $EUID -eq 0 && -n ${TARGET_USER:-} && $TARGET_USER != root ]]; then
      # sudo -n：万一 sudoers 要求密码，直接失败而不是卡在输入密码上
      if command -v sudo >/dev/null 2>&1; then
        sudo -n -u "$TARGET_USER" -H bash "$flag" -c "$curl_cmd"
      elif command -v runuser >/dev/null 2>&1; then
        # runuser 不重置环境，显式给出 HOME，保证读到该用户的 ~/.bashrc
        runuser -u "$TARGET_USER" -- env HOME="$(user_home "$TARGET_USER")" \
          bash "$flag" -c "$curl_cmd"
      else
        bash "$flag" -c "$curl_cmd"
      fi
    else
      bash "$flag" -c "$curl_cmd"
    fi
  }

  rc=0
  code=$(check_in_user_shell -ic 2>"$errtmp") || rc=$?

  if [[ $rc == 5 || $rc == 6 || $rc == 7 || $rc == 28 || ( $rc != 0 && -z $code ) ]]; then
    info "  用户 shell 环境未通过（退出码 $rc），改试直连 / 登录 shell"
    rc=0
    code=$(curl -sS --connect-timeout 6 --max-time 15 -o /dev/null -w '%{http_code}' \
           --cacert "$BUNDLE_FILE" "$TEST_URL" 2>"$errtmp") || rc=$?
    if [[ $rc == 5 || $rc == 6 || $rc == 7 || $rc == 28 || ( $rc != 0 && -z $code ) ]]; then
      rc=0
      code=$(check_in_user_shell -lc 2>"$errtmp") || rc=$?
    fi
  fi

  # bash -i 在无终端时会先打两行 job control 警告，取尾部才能看到 curl 的错误
  msg=$(tail -c 300 "$errtmp" | tr '\n' ' ')
  rm -f "$errtmp"
  case $rc in
    0)
      # .bashrc 可能往 stdout 打 banner，HTTP 码总在最后 3 位
      info "证书生效检查：通过（HTTP ${code: -3}）"
      ;;
    60|51|58|59|77|83|90|91)
      warn "证书生效检查：失败（TLS 证书不被信任，curl 退出码 $rc）"
      warn "  请确认提供的是该站点证书链对应的根证书；$msg"
      ;;
    5|6)
      warn "证书生效检查：跳过（域名无法解析，与证书无关）：$msg"
      ;;
    7|28)
      warn "证书生效检查：跳过（连不上站点，可能未配置代理或网络不通）：$msg"
      ;;
    *)
      warn "证书生效检查：失败（curl 退出码 $rc）：$msg"
      ;;
  esac
}

remove_managed_block() {
  local file=$1 tmp
  if [[ ! -f $file ]]; then
    return 0
  fi
  if ! grep -qF "$BLOCK_BEGIN" "$file"; then
    return 0
  fi
  if (( DRY_RUN )); then
    printf '[DRY]   clean %s\n' "$file"
    return 0
  fi
  tmp=$(mktemp)
  strip_managed_block "$file" >"$tmp"
  chmod --reference="$file" "$tmp" 2>/dev/null || chmod 0644 "$tmp"
  mv -f "$tmp" "$file"
}

upsert_managed_block() {
  local file=$1 block=$2 tmp
  if (( DRY_RUN )); then
    printf '[DRY]   update %s\n' "$file"
    return 0
  fi
  if [[ ! -f $file ]]; then
    : >"$file"
  fi
  tmp=$(mktemp)
  if grep -qF "$BLOCK_BEGIN" "$file"; then
    strip_managed_block "$file" >"$tmp"
  else
    cat "$file" >"$tmp"
  fi
  printf '\n' >>"$tmp"
  cat "$block" >>"$tmp"
  chmod --reference="$file" "$tmp" 2>/dev/null || chmod 0644 "$tmp"
  mv -f "$tmp" "$file"
}

write_user_blocks() {
  local dir=$1 bashrc_block wgetrc_block
  bashrc_block=$WORK_DIR/bashrc.block
  wgetrc_block=$WORK_DIR/wgetrc.block

  {
    printf '%s\n' "$BLOCK_BEGIN"
    printf '# 用户级企业根证书（由 corp-ca-setup.sh 生成，无需 root）\n'
    printf 'export SSL_CERT_FILE="$HOME/.corp-ca/bundle.pem"\n'
    printf 'export REQUESTS_CA_BUNDLE="$SSL_CERT_FILE"\n'
    printf 'export CURL_CA_BUNDLE="$SSL_CERT_FILE"\n'
    printf 'export PIP_CERT="$SSL_CERT_FILE"\n'
    printf 'export GIT_SSL_CAINFO="$SSL_CERT_FILE"\n'
    printf 'export AWS_CA_BUNDLE="$SSL_CERT_FILE"\n'
    printf 'export npm_config_cafile="$SSL_CERT_FILE"\n'
    printf 'export NODE_EXTRA_CA_CERTS="$HOME/.corp-ca/corp-ca.pem"\n'
    printf 'export DENO_CERT="$HOME/.corp-ca/corp-ca.pem"\n'
    printf '%s\n' "$BLOCK_END"
  } >"$bashrc_block"

  {
    printf '%s\n' "$BLOCK_BEGIN"
    printf 'ca_certificate = %s\n' "$dir/bundle.pem"
    printf '%s\n' "$BLOCK_END"
  } >"$wgetrc_block"

  upsert_managed_block "$HOME/.bashrc" "$bashrc_block"
  upsert_managed_block "$HOME/.wgetrc" "$wgetrc_block"
}

install_user() {
  local count sys_bundle dir
  if [[ -z $CERT_SRC ]]; then
    die "请提供证书文件路径（--help 查看用法）"
  fi
  if [[ ! -r $CERT_SRC ]]; then
    die "无法读取证书文件：$CERT_SRC"
  fi
  if ! command -v openssl >/dev/null 2>&1; then
    die "缺少 openssl 命令"
  fi
  if [[ -z ${HOME:-} ]]; then
    die "HOME 未设置，无法进行用户级安装"
  fi
  if (( ENABLE_JAVA )); then
    warn "用户模式不处理 Java cacerts，已忽略 --java"
  fi

  dir=$HOME/.corp-ca
  BUNDLE_FILE=$dir/bundle.pem
  CORP_PEM=$dir/corp-ca.pem
  info "用户级安装（无需 root），目录：$dir"

  WORK_DIR=$(mktemp -d)
  trap 'rm -rf "$WORK_DIR"' EXIT

  count=$(prepare_certs "$CERT_SRC" "$WORK_DIR")
  (( count > 0 )) || die "没有解析到任何证书"
  info "从 $CERT_SRC 解析到 $count 张证书"
  validate_certs "$WORK_DIR" "$count"

  run mkdir -p "$dir"
  cat "$WORK_DIR"/cert-*.pem | put_file "$CORP_PEM"
  if sys_bundle=$(detect_sys_bundle); then
    {
      cat "$sys_bundle"
      cat "$WORK_DIR"/cert-*.pem
    } | put_file "$BUNDLE_FILE"
  else
    warn "未找到系统 CA bundle，bundle 仅包含企业证书，公共站点可能受影响"
    cat "$WORK_DIR"/cert-*.pem | put_file "$BUNDLE_FILE"
  fi

  write_user_blocks "$dir"
  verify_bundles "$WORK_DIR" "$count"
  test_url

  info "安装完成"
  info "  CA bundle : $BUNDLE_FILE"
  info "  shell 配置: $HOME/.bashrc"
  info "  wget 配置 : $HOME/.wgetrc"
  info "新开终端，或执行：source ~/.bashrc"
}

uninstall_user() {
  local dir
  if [[ -z ${HOME:-} ]]; then
    die "HOME 未设置"
  fi
  dir=$HOME/.corp-ca
  info "卸载用户级 corp-ca 配置"
  remove_managed_block "$HOME/.bashrc"
  remove_managed_block "$HOME/.wgetrc"
  run rm -rf -- "$dir"
  info "卸载完成。重新登录，或新开终端后生效。"
}

uninstall() {
  local home rc tmp
  setup_backend
  info "开始卸载 corp-ca 相关配置"

  remove_previous_anchors
  run rm -f -- "$PROFILE_FILE"

  home=$(user_home "$TARGET_USER")
  rc=$home/.bashrc
  if [[ -f $rc ]] && grep -qF "$BLOCK_BEGIN" "$rc"; then
    if (( DRY_RUN )); then
      printf '[DRY]   clean %s\n' "$rc"
    else
      tmp=$(mktemp)
      strip_managed_block "$rc" >"$tmp"
      chmod --reference="$rc" "$tmp" 2>/dev/null || chmod 0644 "$tmp"
      mv -f "$tmp" "$rc"
      chown "$TARGET_USER": "$rc" 2>/dev/null || true
    fi
  fi

  refresh_trust
  run rm -rf -- "$BUNDLE_DIR"
  remove_java_certs
  info "卸载完成。已登录的 shell 需重新登录，或手动 unset 相关变量。"
}

install_ca() {
  local count
  if [[ -z $CERT_SRC ]]; then
    die "请提供证书文件路径（--help 查看用法）"
  fi
  if [[ ! -r $CERT_SRC ]]; then
    die "无法读取证书文件：$CERT_SRC"
  fi
  if ! command -v openssl >/dev/null 2>&1; then
    die "缺少 openssl 命令"
  fi

  setup_backend
  info "发行版证书管理：$(detect_family)，锚点目录：$ANCHOR_DIR"

  WORK_DIR=$(mktemp -d)
  trap 'rm -rf "$WORK_DIR"' EXIT

  count=$(prepare_certs "$CERT_SRC" "$WORK_DIR")
  (( count > 0 )) || die "没有解析到任何证书"
  info "从 $CERT_SRC 解析到 $count 张证书"
  validate_certs "$WORK_DIR" "$count"

  remove_previous_anchors
  install_anchors "$WORK_DIR" "$count"
  refresh_trust
  build_bundles "$WORK_DIR" "$count"
  write_profile_file
  ensure_bashrc_block "$TARGET_USER"
  import_java_certs "$WORK_DIR" "$count"
  verify_bundles "$WORK_DIR" "$count"
  test_url

  info "安装完成"
  info "  CA bundle : $BUNDLE_FILE"
  info "  环境变量  : $PROFILE_FILE"
  info "  shell 配置: $(user_home "$TARGET_USER")/.bashrc（用户 $TARGET_USER）"
  info "新开终端，或执行：source ~/.bashrc"
}

main() {
  parse_args "$@"

  if (( ! DO_UNINSTALL )) && [[ -z $CERT_SRC ]]; then
    resolve_default_cert
  fi

  if (( ! USER_MODE )) && (( EUID != 0 )); then
    USER_MODE=1
    info "当前不是 root，自动使用用户模式（系统级安装请用 sudo 运行）"
  fi

  if (( USER_MODE )); then
    if [[ -n $TARGET_USER ]]; then
      die "--user 只能在系统模式（sudo）下使用"
    fi
    if (( DO_UNINSTALL )); then
      uninstall_user
    else
      install_user
    fi
    return 0
  fi

  if [[ -z $TARGET_USER ]]; then
    if [[ -n ${SUDO_USER:-} && ${SUDO_USER:-} != root ]]; then
      TARGET_USER=$SUDO_USER
    else
      TARGET_USER=root
    fi
  fi

  if (( DO_UNINSTALL )); then
    uninstall
  else
    install_ca
  fi
}

main "$@"
