# Kubernetes Manifests для Maprox Pipe

Эта папка содержит все необходимые Kubernetes манифесты для развертывания Maprox Pipe.

## 📁 Файлы

- **configmap.yaml** - Основные настройки приложения
- **balancer.yaml** - Балансировщик нагрузки
- **galileo.yaml** - Обработчик протокола Galileo

## 🚀 Быстрый запуск



### Развертывание по частям
```bash
# 1. Создание ConfigMap
kubectl apply -f configmap.yaml

# 2. Развертывание компонентов
kubectl apply -f balancer.yaml
kubectl apply -f galileo.yaml
```

## ⚠️ Важно

**Redis и RabbitMQ должны быть уже развернуты в кластере:**
- Redis: `redis:6379`
- RabbitMQ: `rabbitmq:5672`

**Secret 'rabbitmq' должен быть уже создан в кластере с ключами:**
- `rabbitmq-user` - имя пользователя RabbitMQ (например: admin)
- `rabbitmq-password` - пароль RabbitMQ (например: your-secure-password)

**Переменные окружения:**
- `AMQP_USERNAME` - имя пользователя RabbitMQ (из секрета)
- `AMQP_PASSWORD` - пароль RabbitMQ (из секрета)
- `REDIS_HOST` - хост Redis сервера (например: redis)
- `REDIS_PORT` - порт Redis сервера (обычно 6379)
- `REDIS_PASS` - пароль Redis (пустой по умолчанию)

## 🔧 Управление

### Linux/macOS
Используйте скрипт `deploy.sh` для удобного управления:

```bash
# Развертывание
./deploy.sh deploy

# Статус
./deploy.sh status

# Логи
./deploy.sh logs galileo

# Удаление
./deploy.sh delete
```

### Windows
Используйте скрипт `deploy.cmd` для Command Prompt или `deploy.ps1` для PowerShell:

**Command Prompt (deploy.cmd):**
```cmd
REM Развертывание
deploy.cmd deploy

REM Статус
deploy.cmd status

REM Логи
deploy.cmd logs galileo

REM Удаление
deploy.cmd delete
```

**PowerShell (deploy.ps1):**
```powershell
# Развертывание
.\deploy.ps1 deploy

# Статус
.\deploy.ps1 status

# Логи
.\deploy.ps1 logs

# Удаление
.\deploy.ps1 delete
```

## 📊 Порты

- **Galileo Handler**: 21001 (внутренний), 30001 (NodePort)
- **Балансировщик**: внутренний только

## 🔍 Отладка

```bash
# Проверка статуса
kubectl get pods -n o2

# Логи балансировщика
kubectl logs -f deployment/pipe-balancer -n o2

# Логи Galileo
kubectl logs -f deployment/pipe-galileo -n o2
```

## 📝 Настройка

### Изменение конфигурации
1. Отредактируйте `configmap.yaml`
2. Примените изменения: `kubectl apply -f configmap.yaml`
3. Перезапустите Pod'ы: `kubectl rollout restart deployment/pipe-balancer -n o2`

### Масштабирование
```bash
# Увеличить количество реплик балансировщика
kubectl scale deployment pipe-balancer --replicas=3 -n o2

# Увеличить количество реплик обработчика Galileo
kubectl scale deployment pipe-galileo --replicas=2 -n o2
```

### Ресурсы
По умолчанию установлены следующие лимиты:
- Balancer: 128Mi-256Mi RAM, 100m-200m CPU
- Galileo Handler: 128Mi-256Mi RAM, 100m-200m CPU

## 🚨 Устранение неполадок

### Pod не запускается
```bash
# Проверить статус Pod
kubectl get pods -n o2

# Посмотреть логи
kubectl logs <pod-name> -n o2

# Проверить события
kubectl describe pod <pod-name> -n o2
```

### Сервис недоступен
```bash
# Проверить Service
kubectl get service <service-name> -n o2

# Проверить Endpoints
kubectl get endpoints <service-name> -n o2
```

### Проблемы с подключением к Redis/RabbitMQ
```bash
# Проверить доступность Redis
kubectl exec -it <pod-name> -n o2 -- nc -zv redis 6379

# Проверить доступность RabbitMQ
kubectl exec -it <pod-name> -n o2 -- nc -zv rabbitmq 5672

# Проверить переменные окружения
kubectl exec -it <pod-name> -n o2 -- env | grep -E "(REDIS_HOST|REDIS_PORT|REDIS_PASS|AMQP_HOST|AMQP_PORT|AMQP_USERNAME|AMQP_PASSWORD)"
```

## 🏗 Откуда берётся образ и как он попадает в кластер

- Образ `maprox/pipe` собирается **автоматической сборкой Docker Hub** из
  `github.com/maprox/pipe` (ветка `master`): в API репозитория стоит
  `is_automated: true`, среди тегов есть `latest` и short-SHA коммита
  (`49dff1b`), а в репозитории нет ни одного CI-файла (`.github/`,
  `.forgejo/`, `.gitlab-ci.yml`, `Jenkinsfile`, `.woodpecker*` - пусто;
  `.travis.yml` устарел и сборку не запускает).
- Деплой ссылается на **незафиксированный** тег `maprox/pipe` при
  `imagePullPolicy: Always`, поэтому мердж в `master` меняет поведение пода
  при ближайшем рестарте, без явного релиза. Тот же образ использует
  `pipe-galileo`.
- Раскатка (вручную, у того, кто имеет доступ к кластеру):

```bash
# 1. дождаться сборки на Hub (тег latest должен получить новый digest)
curl -s https://hub.docker.com/v2/repositories/maprox/pipe/tags/latest \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["digest"], d["tag_last_pushed"])'

# 2. применить манифесты и перезапустить
kubectl apply -f k8s/configmap.yaml -f k8s/balancer.yaml
kubectl -n o2 rollout restart deployment/pipe-balancer

# 3. откат - вернуть предыдущий digest (rollout undo не помогает: тег moving)
kubectl -n o2 set image deployment/pipe-balancer balancer=maprox/pipe@sha256:<digest>
```

## 📏 Как проверить ограничители памяти балансировщика

Сравниваются два числа до и после раскатки: глубина очереди и RSS пода.
Для ориентира - замеры 2026.12.24 до фикса: `messages_unacknowledged` равнялся
всему содержимому очереди (33529 пакетов, 28 MiB в брокере), под умирал по
OOMKilled через 17-19 секунд, `restartCount` = 1972.

```bash
# 1) очередь устройств: ready/unacknowledged/consumers + память в брокере
kubectl -n o2 exec rabbitmq-0 -- rabbitmqctl list_queues \
  name messages messages_unacknowledged consumers memory \
  | grep prod.mon.device.packet

# 2) RSS пода (ожидание - плато ~30-60 MiB, а не линейный рост до 256 MiB)
kubectl -n o2 top pod -l app=pipe-balancer
kubectl -n o2 exec deploy/pipe-balancer -- sh -c \
  'cat /sys/fs/cgroup/memory.current 2>/dev/null || cat /sys/fs/cgroup/memory/memory.usage_in_bytes'

# 3) рестарты и причина смерти контейнера (OOMKilled быть не должно)
kubectl -n o2 get pod -l app=pipe-balancer -o jsonpath='{.items[*].status.containerStatuses[0].restartCount}{"\n"}'
kubectl -n o2 get pod -l app=pipe-balancer -o jsonpath='{.items[*].status.containerStatuses[0].lastState.terminated.reason}{"\n"}'
```

Ожидание: `messages_unacknowledged` по каждой очереди устройства не выше
`BALANCER_PREFETCH_COUNT` (100) - остальной бэклог остаётся в `messages`, то есть
в брокере, а не в памяти пода.

Раз в минуту балансировщик пишет в лог строку
`ReceiverThread::Buffered <N> packet(s) for <M> device(s), requeued: ...` -
по ней видно, что буфер держится на уровне лимита. Если появляется
`WARNING: Buffer overflow ... packet requeued`, низ (`mon.device.packet.receive`
и последующая обработка) не успевает разбирать пакеты: лимиты тогда крутят не
вверх, а чинят потребителей.

## 📚 Дополнительные ресурсы

- [Kubernetes Documentation](https://kubernetes.io/docs/)
- [kubectl Cheat Sheet](https://kubernetes.io/docs/reference/kubectl/cheatsheet/)
- [Основная документация](../README.md)
