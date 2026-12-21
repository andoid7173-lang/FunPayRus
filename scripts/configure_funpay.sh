#!/usr/bin/env bash
set -Eeuo pipefail

CONF_DIR=/etc/funpayrus
CONF_FILE="$CONF_DIR/funpay.env"
if [[ "$EUID" -ne 0 ]]; then
  echo 'Запустите: sudo bash scripts/configure_funpay.sh' >&2
  exit 1
fi
if [[ ! -d "$CONF_DIR" ]] || ! getent group funpayrus >/dev/null; then
  echo 'Сначала установите FunPay Rus через install.sh.' >&2
  exit 1
fi
if [[ -L "$CONF_FILE" ]]; then
  echo 'Небезопасный путь к файлу конфигурации (ссылка).' >&2
  exit 1
fi
SERVICE=funpayrus.service
DROP_DIR=/etc/systemd/system/funpayrus.service.d

apply_config() {
  systemctl daemon-reload
  # Older installs may only load bot.env. Preserve existing unit and Outlook.
  local files
  files="$(systemctl show "$SERVICE" --property=EnvironmentFiles --value)"
  if [[ "$files" != *"$CONF_FILE "* && "$files" != *"$CONF_FILE" ]]; then
    install -d -m 0755 "$DROP_DIR"
    local drop="$DROP_DIR/90-funpay-key.conf"
    if [[ -e "$drop" || -L "$drop" ]]; then
      echo 'Проверьте EnvironmentFile в службе. Существующее дополнение не изменено.' >&2
      return 1
    fi
    printf '[Service]\nEnvironmentFile=-%s\n' "$CONF_FILE" > "$drop"
    chmod 0644 "$drop"
    systemctl daemon-reload
  fi
  if ! systemctl restart "$SERVICE" || ! systemctl is-active --quiet "$SERVICE"; then
    echo 'Не удалось запустить funpayrus. Проверьте службу на VPS.' >&2
    return 1
  fi
  echo 'Служба перезапущена. Проверьте /diagnostics и /funpay в личном чате бота.'
}

if [[ "${1:-}" == '--remove' ]]; then
  rm -f -- "$CONF_FILE"
  echo 'Golden Key удалён из конфигурации VPS.'
  systemctl daemon-reload
  systemctl try-restart "$SERVICE"
  exit 0
fi
if [[ "${1:-}" == '--apply' ]]; then
  if [[ ! -f "$CONF_FILE" ]]; then
    echo 'Файл funpay.env не найден. Запустите скрипт без --apply на VPS бота.' >&2
    exit 1
  fi
  # Never source an environment file as root or print its contents.
  if ! LC_ALL=C grep -Exq 'FUNPAY_GOLDEN_KEY=[A-Za-z0-9_-]{16,256}' "$CONF_FILE" ||
     [[ "$(grep -Ec '^[[:space:]]*FUNPAY_GOLDEN_KEY[[:space:]]*=' "$CONF_FILE")" != 1 ]]; then
    echo 'Проверьте формат Golden Key. Повторите настройку без --apply.' >&2
    exit 1
  fi
  chown root:funpayrus "$CONF_FILE"
  chmod 0640 "$CONF_FILE"
  apply_config
  exit 0
fi
if [[ "${1:-}" != '' ]]; then
  echo 'Использование: sudo bash scripts/configure_funpay.sh [--apply|--remove]' >&2
  exit 1
fi
if [[ ! -r /dev/tty ]]; then
  echo 'Нужен интерактивный терминал.' >&2
  exit 1
fi
printf '%s\n' '🔑 После сохранения служба перезапустится с текущими настройками магазина.'
printf '%s\n' 'Ключ останется только в /etc/funpayrus/funpay.env.'
printf '%s\n' 'Не отправляйте Golden Key в Telegram, GitHub или сюда в чат.'
read -r -s -p 'Golden Key (символы скрыты): ' KEY </dev/tty
printf '\n'
if [[ ! "$KEY" =~ ^[A-Za-z0-9_-]{16,256}$ ]]; then
  echo 'Неверный формат Golden Key; данные не записаны.' >&2
  exit 1
fi
umask 077
TMPFILE="$(mktemp "$CONF_DIR/.funpay.env.XXXXXX")"
trap 'rm -f -- "$TMPFILE"' EXIT
printf 'FUNPAY_GOLDEN_KEY=%s\n' "$KEY" > "$TMPFILE"
chown root:funpayrus "$TMPFILE"
chmod 0640 "$TMPFILE"
mv -f "$TMPFILE" "$CONF_FILE"
trap - EXIT
unset KEY
echo '✅ Golden Key сохранён локально.'
apply_config
