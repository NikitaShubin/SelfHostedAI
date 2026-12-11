#!/bin/bash
# Основной скрипт запуска AI-стека

cd "$(cd "$(dirname "$0")" && pwd)" || exit

if [ -t 1 ]; then
    GREEN='\033[1;32m'; RED='\033[1;31m'; YELLOW='\033[1;33m'
    BLUE='\033[1;36m'; PURPLE='\033[1;35m'; CYAN='\033[1;34m'
    BOLD='\033[1m'; DIM='\033[2m'; NC='\033[0m'
else
    GREEN=''; RED=''; YELLOW=''; BLUE=''; PURPLE=''; CYAN=''; BOLD=''; DIM=''; NC=''
fi

source "./lib.sh"

# Флаг строгого режима: --strict / STRICT_PORTS=1 → вместо подбора свободного порта
# останавливаемся с ошибкой при занятости порта (прежнее поведение check_port_conflicts)
STRICT=0
for arg in "$@"; do
    case "$arg" in
        --strict) STRICT=1 ;;
        -s) STRICT=1 ;;
        *) ;;
    esac
done
[ "${STRICT_PORTS:-0}" = "1" ] && STRICT=1

echo ""
echo -e "${BLUE}════════════════════════════════════════${NC}"
echo -e "${BLUE}  Запуск AI стека${NC}"
echo -e "${BLUE}════════════════════════════════════════${NC}"
echo ""

if [ "$STRICT" = "1" ]; then
    echo -e "${BOLD}🔍 Проверка портов (строгий режим)...${NC}"
    OLLAMA_PORT=$(get_default_host_port ollama 11434)
    DASHBOARD_PORT=$(get_default_host_port dashboard 5000)
    WEBUI_PORT=$(get_default_host_port webui 8080)
    if ! check_port_conflicts \
        "${OLLAMA_PORT}:Ollama" \
        "${DASHBOARD_PORT}:Dashboard" \
        "${WEBUI_PORT}:WebUI"; then
        echo ""
        echo -e "${YELLOW}💡 Измените порты в docker-compose.yaml и перезапустите, или запустите без --strict для авто-подбора свободных портов${NC}"
        exit 1
    fi
    echo -e "  ${GREEN}✅ Все порты свободны${NC}"
else
    echo -e "${BOLD}🔍 Подбор портов (при занятости будет выбран свободный)...${NC}"
    ensure_free_ports \
        "OLLAMA_PORT:ollama:11434" \
        "WEBUI_PORT:webui:8080" \
        "DASHBOARD_PORT:dashboard:5000" \
        "NGINX_HTTP_PORT:nginx:80" \
        "NGINX_HTTPS_PORT:nginx:443"
fi
echo ""

echo -e "${BOLD}🔐 Подготовка SSL (автоопределение внешних IP)...${NC}"
export SSL_SAN_IPS="$(get_external_host_ips)"
if [ -n "$SSL_SAN_IPS" ]; then
    echo -e "  ${GREEN}✅${NC} Внешние адреса для сертификата: ${SSL_SAN_IPS//IP:/ }"
else
    echo -e "  ${YELLOW}⚠  Внешние IP не найдены — сертификат будет только на localhost${NC}"
fi
echo ""

echo -e "${BOLD}🚀 Сборка и запуск контейнеров...${NC}"
docker compose build 2>&1 | sed 's/^/   /'
BUILD_RC=${PIPESTATUS[0]}
if [ "$BUILD_RC" -ne 0 ]; then
    echo ""
    echo -e "${RED}❌ Ошибка сборки образов (код ${BUILD_RC})${NC}"
    exit 1
fi

docker compose up -d 2>&1 | sed 's/^/   /'
UP_RC=${PIPESTATUS[0]}
if [ "$UP_RC" -ne 0 ]; then
    echo ""
    echo -e "${RED}❌ Не удалось запустить контейнеры (код ${UP_RC})${NC}"
    echo -e "${DIM}Проверьте состояние: docker compose ps -a${NC}"
    exit 1
fi
echo ""

EXPECTED=$(grep -v '^#' "./models.txt" 2>/dev/null | grep -v '^$' | sed 's/#.*$//' | wc -l)
echo -e "${DIM}Ожидается моделей:${NC} ${BOLD}${EXPECTED}${NC}"

echo ""
echo -e "${DIM}⏳ Ожидание запуска сервисов...${NC}"

WAIT_START=$(date +%s)
TIMEOUT=120
FAILED=0

wait_service() {
    local name=$1 url=$2 color=$3
    echo -ne "  ${DIM}${name}...${NC}"
    while true; do
        if timeout 3 curl -s "$url" > /dev/null 2>&1; then
            echo -e "\r  ${color}✅ ${name}${NC}"
            return 0
        fi
        elapsed=$(( $(date +%s) - WAIT_START ))
        if [ "$elapsed" -ge "$TIMEOUT" ]; then
            echo -e "\r  ${RED}❌ ${name} (таймаут ${TIMEOUT}с)${NC}"
            echo "   Проверьте: docker compose logs ${name,,}"
            return 1
        fi
        echo -n "."
        sleep 2
    done
}

wait_service "Ollama"    "http://localhost:${OLLAMA_PORT}/api/tags"       "$GREEN" || FAILED=1
wait_service "Dashboard" "http://localhost:${DASHBOARD_PORT}/api/system-info" "$PURPLE" || FAILED=1
wait_service "WebUI"     "http://localhost:${WEBUI_PORT}"                  "$CYAN" || FAILED=1

echo ""
if [ "$FAILED" -ne 0 ]; then
    echo -e "${RED}❌ Не все сервисы запустились${NC}"
    echo -e "${DIM}Проверьте логи: docker compose logs${NC}"
    exit 1
fi
echo -e "${GREEN}✅ Все сервисы запущены${NC}"
echo ""

wait_start=$(date +%s)
STALL_TIMEOUT=${MODEL_LOAD_STALL_TIMEOUT:-300} # секунд без активной загрузки/новых моделей
LAST_PROGRESS=$wait_start
LAST_LOADED=-1

while true; do
    clear
    elapsed=$(( $(date +%s) - wait_start ))
    mins=$(( elapsed / 60 ))
    secs=$(( elapsed % 60 ))
    echo -e "${BLUE}════════════════════════════════════════${NC}"
    echo -e "${BLUE}  Загрузка моделей — прошло ${mins}м ${secs}с${NC}"
    echo -e "${BLUE}════════════════════════════════════════${NC}"
    echo ""

    "./monitor.sh"
    echo ""

    LOADED=$(curl -s "http://localhost:${OLLAMA_PORT}/api/tags" | grep -o '"name"' | wc -l)
    if [ "$LOADED" -ge "$EXPECTED" ]; then
        echo ""
        echo -e "${GREEN}════════════════════════════════════════${NC}"
        echo -e "${GREEN}  ✅ Все ${EXPECTED} моделей загружены!${NC}"
        echo -e "${GREEN}  🟢 Стек готов к работе${NC}"
        echo -e "${GREEN}════════════════════════════════════════${NC}"
        break
    fi

    # Пока внутри контейнера живёт ollama pull, цикл не прерываем по общему
    # таймауту: большие модели могут качаться часами.
    PULL_ACTIVE=0
    if docker exec ollama ps aux 2>/dev/null | grep -qE "[o]llama pull"; then
        PULL_ACTIVE=1
    fi

    # Прогресс — это либо новая загруженная модель, либо активный pull.
    if [ "$LOADED" -ne "$LAST_LOADED" ] || [ "$PULL_ACTIVE" = "1" ]; then
        LAST_PROGRESS=$(date +%s)
        LAST_LOADED=$LOADED
    fi

    IDLE=$(( $(date +%s) - LAST_PROGRESS ))
    if [ "$IDLE" -ge "$STALL_TIMEOUT" ] && [ "$PULL_ACTIVE" = "0" ]; then
        echo -e "${RED}════════════════════════════════════════${NC}"
        echo -e "${RED}  ❌ Загрузка не продвигается ${STALL_TIMEOUT}с${NC}"
        echo -e "${RED}  Загружено ${LOADED}/${EXPECTED} моделей${NC}"
        echo -e "${RED}  Проверьте: docker compose logs ollama${NC}"
        echo -e "${RED}════════════════════════════════════════${NC}"
        break
    fi

    echo -e "  ${YELLOW}📊${NC} ${BOLD}${LOADED}/${EXPECTED}${NC} моделей"
    sleep 3
done
