#!/usr/bin/env bash
# 提交并推送 game_bot 到 GitHub。
#
# 设计要点：
# - 以 SSH 实际认证到的 GitHub 账号为准，自动纠正 origin 里的账号拼写；
# - 推送前检查仓库是否存在；不存在时优先用 gh / GITHUB_TOKEN 创建，
#   都没有则打开 GitHub 新建仓库页面并退出；
# - 不把 token 写进 remote URL，也不回显 token。
#
# 用法：
#   ./git_push.sh                         # 自动生成提交信息
#   ./git_push.sh "fix: 修复xxx"           # 指定提交信息
#   ./git_push.sh --check                 # 只诊断，不提交/推送
#   ./git_push.sh --repo zhangk1018/game_bot --public "feat: xxx"
#   ./git_push.sh --no-commit             # 只推送已有提交
#
# 可用环境变量：
#   GITHUB_TOKEN   GitHub PAT（创建仓库/HTTPS 备用认证）
#   GITHUB_REPO    覆盖 owner/repo
#   BRANCH         覆盖分支（默认 main）

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"

REMOTE_NAME="origin"
BRANCH="${BRANCH:-main}"
REPO_NAME="$(basename "$REPO_DIR")"
REPO_SLUG="${GITHUB_REPO:-}"
COMMIT_MSG=""
DO_COMMIT=1
DO_PUSH=1
CHECK_ONLY=0
PRIVATE=1

info()  { printf '\033[0;34m[INFO]\033[0m %s\n' "$*"; }
ok()    { printf '\033[0;32m[OK]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[WARN]\033[0m %s\n' "$*"; }
err()   { printf '\033[0;31m[ERROR]\033[0m %s\n' "$*" >&2; }

usage() {
    sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'
    exit 0
}

while [ $# -gt 0 ]; do
    case "$1" in
        -m|--message)
            [ $# -ge 2 ] || { err "--message 需要参数"; exit 1; }
            COMMIT_MSG="$2"; shift 2 ;;
        --repo)
            [ $# -ge 2 ] || { err "--repo 需要 owner/repo"; exit 1; }
            REPO_SLUG="$2"; shift 2 ;;
        --public)
            PRIVATE=0; shift ;;
        --private)
            PRIVATE=1; shift ;;
        --no-commit)
            DO_COMMIT=0; shift ;;
        --no-push)
            DO_PUSH=0; shift ;;
        --check)
            CHECK_ONLY=1; shift ;;
        -h|--help)
            usage ;;
        -*)
            err "未知参数: $1"; exit 1 ;;
        *)
            if [ -z "$COMMIT_MSG" ]; then
                COMMIT_MSG="$1"
            else
                COMMIT_MSG="$COMMIT_MSG $1"
            fi
            shift ;;
    esac
done

# ---------- 1. 前置检查 ----------
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
    err "$REPO_DIR 不是 git 仓库"
    exit 1
}

# ---------- 2. 识别 SSH 实际认证账号 ----------
SSH_OUT="$(ssh -T -o BatchMode=yes -o StrictHostKeyChecking=accept-new git@github.com 2>&1 || true)"
GH_ACCOUNT="$(printf '%s\n' "$SSH_OUT" | sed -n 's/^Hi \([^!]*\)!.*/\1/p' | head -1)"

info "SSH 认证账号: ${GH_ACCOUNT:-<未识别>}"
if [ -z "$GH_ACCOUNT" ]; then
    err "SSH 认证失败，无法识别 GitHub 账号。"
    printf '%s\n' "$SSH_OUT" | head -5
    err "请检查 ~/.ssh/config 与 ssh-add，或先执行: ssh -T git@github.com"
    exit 1
fi

if [ -z "$REPO_SLUG" ]; then
    REPO_SLUG="${GH_ACCOUNT}/${REPO_NAME}"
fi
REMOTE_URL="git@github.com:${REPO_SLUG}.git"

# ---------- 3. 诊断输出 / 修正 origin ----------
CURRENT_URL="$(git remote get-url "$REMOTE_NAME" 2>/dev/null || true)"
info "当前 origin: ${CURRENT_URL:-<未配置>}"
info "目标仓库:   ${REMOTE_URL}"

if [ "$CURRENT_URL" != "$REMOTE_URL" ]; then
    if [ "$CHECK_ONLY" -eq 1 ]; then
        warn "origin 与 SSH 实际账号不一致（--check 模式不修改）"
    else
        warn "origin 与 SSH 实际账号不一致，自动修正为 $REMOTE_URL"
        if [ -n "$CURRENT_URL" ]; then
            git remote set-url "$REMOTE_NAME" "$REMOTE_URL"
        else
            git remote add "$REMOTE_NAME" "$REMOTE_URL"
        fi
    fi
fi

# token 有效性只检测，不回显
TOKEN="${GITHUB_TOKEN:-}"
TOKEN_OK=0
if [ -n "$TOKEN" ]; then
    TOKEN_CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 \
        -H "Authorization: Bearer $TOKEN" https://api.github.com/user || true)"
    if [ "$TOKEN_CODE" = "200" ]; then
        TOKEN_OK=1
        ok "GITHUB_TOKEN 有效"
    else
        warn "GITHUB_TOKEN 无效（HTTP ${TOKEN_CODE:-000}），将不使用"
    fi
else
    info "未设置 GITHUB_TOKEN"
fi

# ---------- 4. 检查远端仓库是否存在 ----------
repo_exists() {
    GIT_SSH_COMMAND="ssh -o BatchMode=yes" \
        git ls-remote --heads "$REMOTE_URL" >/dev/null 2>&1
}

REPO_EXISTS=0
if repo_exists; then
    REPO_EXISTS=1
    ok "远端仓库存在且可访问"
else
    warn "远端仓库不存在或当前账号无权限: $REPO_SLUG"
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
    echo
    echo "诊断结果："
    echo "  SSH 账号:   $GH_ACCOUNT"
    echo "  目标仓库:   $REPO_SLUG"
    echo "  仓库存在:   $([ "$REPO_EXISTS" -eq 1 ] && echo 是 || echo 否)"
    echo "  Token 有效: $([ "$TOKEN_OK" -eq 1 ] && echo 是 || echo 否)"
    echo "  当前分支:   $(git branch --show-current 2>/dev/null || echo '<detached>')"
    echo "  待提交:     $(git status --porcelain | wc -l | tr -d ' ') 个文件"
    exit 0
fi

# ---------- 5. 仓库不存在时尝试创建 ----------
if [ "$REPO_EXISTS" -eq 0 ]; then
    if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
        info "使用 gh 创建仓库 $REPO_SLUG ..."
        gh repo create "$REPO_SLUG" \
            $([ "$PRIVATE" -eq 1 ] && echo "--private" || echo "--public")
        REPO_EXISTS=1
    elif [ "$TOKEN_OK" -eq 1 ]; then
        info "使用 GITHUB_TOKEN 创建仓库 $REPO_SLUG ..."
        OWNER="${REPO_SLUG%%/*}"
        NAME="${REPO_SLUG##*/}"
        if [ "$OWNER" != "$GH_ACCOUNT" ]; then
            err "Token 属于当前登录账号，无法直接创建 $OWNER/$NAME；请用 --repo $GH_ACCOUNT/$NAME"
            exit 1
        fi
        CREATE_CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 30 \
            -X POST \
            -H "Authorization: Bearer $TOKEN" \
            -H "Accept: application/vnd.github+json" \
            https://api.github.com/user/repos \
            -d "{\"name\":\"$NAME\",\"private\":$([ "$PRIVATE" -eq 1 ] && echo true || echo false)}" || true)"
        if [ "$CREATE_CODE" = "201" ] || [ "$CREATE_CODE" = "422" ]; then
            ok "仓库已创建（HTTP $CREATE_CODE）"
            sleep 2
            REPO_EXISTS=1
        else
            err "创建仓库失败（HTTP $CREATE_CODE）"
            exit 1
        fi
    else
        err "远端仓库不存在，且本机没有可用的 gh / GITHUB_TOKEN。"
        echo
        echo "请先在浏览器中创建仓库（默认私有）："
        echo "  https://github.com/new?name=${REPO_NAME}"
        echo "账号选择：${GH_ACCOUNT}"
        echo
        echo "创建完成后重新执行本脚本即可。"
        if command -v open >/dev/null 2>&1; then
            open "https://github.com/new?name=${REPO_NAME}" >/dev/null 2>&1 || true
        fi
        exit 1
    fi
fi

# ---------- 6. 提交 ----------
if [ "$DO_COMMIT" -eq 1 ]; then
    git add -A
    if git diff --cached --quiet; then
        info "没有待提交的改动"
    else
        if [ -z "$COMMIT_MSG" ]; then
            COMMIT_MSG="chore: 自动提交 $(date '+%Y-%m-%d %H:%M:%S')"
        fi
        git commit -m "$COMMIT_MSG"
        ok "已提交: $(git log -1 --oneline)"
    fi
fi

# ---------- 7. 推送 ----------
if [ "$DO_PUSH" -eq 1 ]; then
    CURRENT_BRANCH="$(git branch --show-current)"
    if [ -z "$CURRENT_BRANCH" ]; then
        err "当前处于 detached HEAD，无法推送"
        exit 1
    fi
    if [ "$CURRENT_BRANCH" != "$BRANCH" ]; then
        warn "当前分支是 $CURRENT_BRANCH，推送分支使用 $CURRENT_BRANCH"
        BRANCH="$CURRENT_BRANCH"
    fi

    info "推送到 $REMOTE_NAME/$BRANCH ..."
    if GIT_SSH_COMMAND="ssh -o BatchMode=yes" git push -u "$REMOTE_NAME" "$BRANCH"; then
        ok "推送成功: https://github.com/${REPO_SLUG}"
    else
        err "推送失败。请检查仓库是否存在、SSH key 是否有写权限。"
        exit 1
    fi
fi
