# Перенос любимых песен из Яндекс Музыки в Apple Music

Программа копирует **лайкнутые треки** из Яндекс Музыки в медиатеку Apple Music
и переносит **отдельные плейлисты по названию**.
Она не скачивает аудиофайлы и не удаляет ничего из обоих сервисов.

Полный перенос обрабатывает любимые песни. Для плейлистов есть отдельная команда;
альбомы и любимые артисты автоматически не переносятся.

Инструкция ниже охватывает **Windows** и **macOS** — шаги для каждой системы подписаны отдельно.

## Что понадобится

- **Windows 10 или 11**, либо **macOS** (Apple Silicon или Intel);
- Python 3.12 или новее;
- Git (необязательно — проект можно скачать и обычным ZIP-архивом с GitHub);
- Google Chrome (или встроенный Chromium от Playwright — удобно для **macOS**, если не хотите ставить Chrome);
- действующая подписка Apple Music (подойдёт любой регион App Store — он определится автоматически);
- доступ к Яндекс Музыке;
- стабильный интернет. Если Яндекс Музыка не работает, попробуйте отключить vpn.

## 0. Скачивание проекта с GitHub

### Вариант А — через Git (Windows и macOS)

Откройте PowerShell (**Windows**) или Терминал (**macOS**) в папке, куда хотите скачать проект (например, на Рабочем столе), и выполните:

```bash
git clone https://github.com/EugeneSt27/Yandex-music-to-Apple-music.git
cd Yandex-music-to-Apple-music
```

> **macOS:** при первом запуске `git` система может предложить установить **Command Line Tools** — нажмите **Установить**, дождитесь окончания и повторите команду `git clone ...`.
>
> **Windows:** если `git` не установлен, скачайте его с https://git-scm.com/downloads или воспользуйтесь вариантом Б ниже.

Чтобы позже обновить программу до свежей версии, выполните в папке проекта `git pull` — папка `data` и сохранённые токены при этом не пропадут.

### Вариант Б — скачать ZIP без Git (Windows и macOS)

На странице репозитория на GitHub нажмите зелёную кнопку **Code** → **Download ZIP**, распакуйте архив в удобную папку и откройте в ней терминал (как показано ниже).

Все дальнейшие команды выполняются внутри папки проекта. Если в шаге 0 вы уже выполнили `cd Yandex-music-to-Apple-music`, переходить в папку повторно не нужно.

### Как открыть терминал в папке проекта

#### Windows (PowerShell)

1. Откройте папку проекта `Yandex-music-to-Apple-music` в Проводнике.
2. Щёлкните по адресной строке Проводника.
3. Введите `powershell` и нажмите Enter.

#### macOS (Терминал)

1. Откройте Finder и перейдите к папке проекта `Yandex-music-to-Apple-music`.
2. Нажмите правой кнопкой мыши (или двумя пальцами) по папке `Yandex-music-to-Apple-music` → **Службы** → **Новый терминал по адресу папки**.
   - Либо откройте приложение **Терминал**, введите `cd ` (с пробелом на конце), перетащите папку `Yandex-music-to-Apple-music` в окно терминала и нажмите Enter.

## 1. Установка

### Windows

Установите Python 3.12 с сайта Python. Во время установки оставьте включённым
компонент **Python Launcher**.

Затем по очереди вставьте в PowerShell две команды:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[yandex]"
```

### macOS

Установите Python 3.12 (или новее) с официального сайта python.org или через Homebrew (`brew install python@3.12`).

Затем в Терминале выполните по очереди:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e ".[yandex]"
chmod +x start-transfer.sh
```

> Если у вас установлен другой Python 3.12+ по умолчанию (проверить можно командой `python3 --version`), используйте `python3 -m venv .venv` вместо `python3.12`.

Если на **macOS** вы не используете Google Chrome и хотите открывать окно входа Apple Music во встроенном Chromium, дополнительно установите его одной командой:

```bash
.venv/bin/python -m playwright install chromium
```

Установка выполняется один раз. Если команды закончились без сообщения об ошибке, программа готова.

## 2. Вход в Яндекс Музыку

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\python.exe -m music_transfer auth-yandex
```

**macOS (Терминал):**

```bash
.venv/bin/python -m music_transfer auth-yandex
```

Терминал покажет адрес страницы и короткий код. Откройте страницу, войдите в нужный
аккаунт Яндекса и подтвердите код. Код действует ограниченное время; если он истёк,
запустите команду ещё раз.

> **macOS:** при первом сохранении или чтении токена система может показать окно с запросом доступа к **Связке ключей (Keychain)** для `python` — выберите **Всегда разрешать** (или **Разрешить**), чтобы программа не спрашивала пароль при каждом шаге.

После входа выгрузите свою коллекцию:

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\python.exe -m music_transfer export-yandex
```

**macOS (Терминал):**

```bash
.venv/bin/python -m music_transfer export-yandex
```

В папке `data` появится файл `yandex-....json`. Это локальный снимок коллекции.
Программа не изменяет Яндекс Музыку.

## 3. Вход в Apple Music

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\python.exe -m music_transfer auth-apple
```

**macOS (Терминал):**

```bash
.venv/bin/python -m music_transfer auth-apple
```

Откроется отдельное окно Google Chrome (или Chromium от Playwright, если Chrome не установлен):

1. Войдите в нужный Apple-аккаунт.
2. Откройте медиатеку или плейлисты Apple Music.
3. Дождитесь, пока окно браузера закроется само и терминал сообщит, что сессия сохранена.

Проверьте вход:

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\python.exe -m music_transfer probe-apple
```

**macOS (Терминал):**

```bash
.venv/bin/python -m music_transfer probe-apple
```

Должно появиться сообщение вида `Apple Music: storefront us; доступ к библиотеке подтверждён.` Код `storefront` показывает регион вашего App Store (например, `us`, `kz`, `tr`, `ru`, `de`) — программа определяет его автоматически по вошедшему Apple-аккаунту, вручную задавать регион нигде не нужно.

## 4. Полный перенос

**Windows (PowerShell):**

```powershell
.\start-transfer.cmd --thorough --allow-alternates --deep-search
```

**macOS (Терминал):**

```bash
./start-transfer.sh --thorough --allow-alternates --deep-search
```

> На **macOS** скрипт `start-transfer.sh` автоматически запускает перенос через `caffeinate -i`, чтобы Mac не засыпал во время длительной работы (при этом крышку ноутбука закрывать не нужно).

Программа автоматически возьмёт самый новый снимок Яндекса из папки `data`.

Во время работы она:

1. прочитает текущую медиатеку Apple Music;
2. пропустит песни, которые уже там есть;
3. найдёт соответствия в каталоге нужного региона;
4. добавит только достаточно надёжные совпадения;
5. сохранит спорные и ненайденные песни для ручной проверки.

Первый запуск большой коллекции может занять несколько часов. Не закрывайте окно
терминала (PowerShell / Терминал) и не выключайте компьютер. Если связь пропала или Apple
временно ограничила число запросов, повторите **ту же команду**. Программа продолжит
сохранённый перенос и не станет вслепую добавлять те же песни повторно.

## Отдельный перенос плейлиста по названию

Если вы продолжали пользоваться Яндекс Музыкой, сначала обновите снимок,
чтобы в нём были последние плейлисты и изменения:

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\python.exe -m music_transfer export-yandex
.\.venv\Scripts\python.exe -m music_transfer list-playlists
```

**macOS (Терминал):**

```bash
.venv/bin/python -m music_transfer export-yandex
.venv/bin/python -m music_transfer list-playlists
```

Найдите нужное название и запустите предварительное сопоставление:

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\python.exe -m music_transfer transfer-playlist --name "В дорогу"
```

**macOS (Терминал):**

```bash
.venv/bin/python -m music_transfer transfer-playlist --name "В дорогу"
```

Название указывается полностью; регистр букв не важен. По умолчанию используется
последний снимок. Для конкретного снимка добавьте `--snapshot "data\yandex-ИМЯ.json"`
(**Windows**) или `--snapshot "data/yandex-ИМЯ.json"` (**macOS**).
Если несколько плейлистов называются одинаково, используйте ID из `list-playlists`
вместо названия: `transfer-playlist --playlist-id "12345:1000"`.

Посмотрите отчёт `data/playlist-....md` (`data\playlist-....md` на Windows), затем создайте плейлист:

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\python.exe -m music_transfer transfer-playlist --name "В дорогу" --execute
```

**macOS (Терминал):**

```bash
.venv/bin/python -m music_transfer transfer-playlist --name "В дорогу" --execute
```

В Apple Music создаётся новый плейлист с исходным названием и описанием. Порядок
и повторные позиции сохраняются для найденных песен. Добавляются только надёжные
совпадения; спорные и ненайденные позиции пропускаются и остаются в отчётах `.json`
и `.md`. Если ни одна песня непустого плейлиста не сопоставлена, он не создаётся.
По умолчанию `transfer-playlist` сразу запускает полный поиск: расширенный поиск
в iTunes, прямой глубокий поиск в каталоге Apple и подбор альтернативных версий
того же исполнителя. Если нужен быстрый или более строгий проход, используйте
флаги `--no-thorough`, `--no-deep-search` или `--no-allow-alternates`.

Повторный запуск для того же содержимого и Apple-аккаунта использует сохранённый
результат и не создаёт ещё одну копию. Если содержимое плейлиста изменилось,
это отдельный перенос: будет создан новый плейлист, прежний не обновляется.
Существующие плейлисты Apple с таким же названием не изменяются.
При обрыве связи во время создания результат может быть неизвестен: программа
блокирует повторную отправку, а плейлист нужно проверить в Apple Music вручную.
Журнал хранится в `data/transfer.sqlite` (`data\transfer.sqlite` на Windows); не удаляйте его для повторного запуска.

## Настройки поиска и версий треков

По умолчанию включены следующие параметры:

- `playlist_thorough`: `true` — полный поиск для команды `transfer-playlist`;
- `playlist_allow_alternates`: `true` — принимать другую версию той же песни у того же артиста при переносе плейлиста;
- `playlist_deep_search`: `true` — расширять поиск прямыми запросами в каталог Apple;
- `prefer_explicit`: `true` — при наличии нескольких версий одного трека выбирать вариант без цензуры (`Explicit` / `E`, а не `Clean`);
- `prefer_deluxe`: `true` — при прочих равных предпочитать трек с `Deluxe`-издания альбома.

Любой параметр можно отключить на один запуск флагами командной строки
(`--no-prefer-explicit`, `--no-prefer-deluxe`, `--no-thorough`, `--no-deep-search`,
`--no-allow-alternates`) или задать постоянно в файле `data/settings.json` (`data\settings.json` на Windows):

```json
{
  "playlist_thorough": true,
  "playlist_allow_alternates": true,
  "playlist_deep_search": true,
  "prefer_explicit": true,
  "prefer_deluxe": true
}
```

## 5. Где посмотреть результат

Все результаты находятся в папке `data`:

- `not-added-....csv` — песни, которые ещё не подтверждены в Apple Music;
- `manual-checklist-thorough-....csv` — итоговый список для ручной проверки;
- `transfer-....log` — журнал запуска;
- `transfer.sqlite` — технический журнал, по которому продолжается прерванный перенос;
- `search-cache.sqlite` — сохранённые результаты поиска.

Файлы CSV можно открыть в Excel (на **Windows** и **macOS**) или в **Numbers** (на **macOS**). Статусы в `not-added-....csv`:

- `unresolved` — уверенное совпадение не найдено;
- `ambiguous` — найдено несколько похожих вариантов;
- `submitted` — Apple принял запрос, но песня ещё не появилась при проверке.

`submitted` не означает ошибку. Подождите несколько минут и повторите основную команду.

## Ручная обработка остатка

Самый простой вариант — открыть последний `manual-checklist-thorough-....csv`, найти
песни по ссылкам из столбцов `candidate_url` или `apple_search` и добавить их вручную
в приложении Apple Music.

Можно также поручить добавление программе:

1. В столбец `manual_result` вставьте ссылку именно на выбранную песню Apple Music.
2. Не меняйте остальные столбцы.
3. Сохраните файл именно как CSV UTF-8, а не как `.xlsx` или `.numbers`.
4. Сначала выполните предварительную проверку, подставив настоящие имена файлов:

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\python.exe -m music_transfer apply-manual-review --snapshot "data\yandex-ИМЯ.json" --checklist "data\manual-checklist-thorough-ИМЯ.csv"
```

**macOS (Терминал):**

```bash
.venv/bin/python -m music_transfer apply-manual-review --snapshot "data/yandex-ИМЯ.json" --checklist "data/manual-checklist-thorough-ИМЯ.csv"
```

Если показанный план верен, повторите команду с флагом `--execute`:

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\python.exe -m music_transfer apply-manual-review --snapshot "data\yandex-ИМЯ.json" --checklist "data\manual-checklist-thorough-ИМЯ.csv" --execute
```

**macOS (Терминал):**

```bash
.venv/bin/python -m music_transfer apply-manual-review --snapshot "data/yandex-ИМЯ.json" --checklist "data/manual-checklist-thorough-ИМЯ.csv" --execute
```

## Перенос в другой Apple-аккаунт

1. Снова запустите `auth-apple`.
2. В открывшемся окне браузера выйдите из прежнего Apple-аккаунта и войдите в новый.
3. Выполните `probe-apple`.
4. Повторите команду полного переноса.

Для нового аккаунта создаётся отдельный журнал. Сохранённый поисковый кэш используется
повторно, если регион каталога тот же. Уже имеющиеся в новом аккаунте песни будут
пропущены.

## Безопасность и личные данные

- Токены Яндекса и Apple хранятся только в системном хранилище: **Windows Credential Manager** (на **Windows**) или **Связке ключей / Keychain** (на **macOS**).
- Токены не записываются в исходный код, `.env`, отчёты или логи.
- Папка `data` не попадает в Git, но содержит снимок вашей коллекции и локальный профиль
  браузера с данными сессии. Не отправляйте эту папку другим людям и не загружайте её в
  облако или публичный репозиторий.
- Не присылайте никому содержимое системного хранилища учётных данных, HTTP-заголовки, файлы
  профиля браузера или коды входа.

## Частые проблемы

### «Сначала выполните auth-yandex»

Повторите команду входа в Яндекс из раздела 2.

### «Сначала выполните auth-apple» или Apple не отвечает

Повторите `auth-apple`, затем `probe-apple`. Убедитесь, что в открывшемся браузере выполнен вход именно в тот
Apple-аккаунт, в который нужен перенос.

### Команда `py` не найдена (Windows)

Python не установлен или установлен без Python Launcher. Установите Python 3.12 заново
и включите Python Launcher.

### Команда `python3.12` не найдена (macOS)

Установите Python 3.12+ с python.org или через Homebrew (`brew install python@3.12`).
Если Python 3.12+ уже установлен под именем `python3` (проверьте `python3 --version`),
используйте `python3 -m venv .venv`.

### `Permission denied` при запуске `./start-transfer.sh` (macOS)

Выдайте скрипту право на запуск:

```bash
chmod +x start-transfer.sh
```

Либо запускайте напрямую через `bash`:

```bash
bash ./start-transfer.sh --thorough --allow-alternates --deep-search
```

### Запрос доступа к Связке ключей / Keychain (macOS)

macOS запрашивает разрешение на чтение и запись токенов в Связку ключей при первом запуске.
Нажмите **Всегда разрешать** (или **Разрешить**), введите пароль от учётной записи Mac и при необходимости
проверьте доступ через `probe-apple`.

### Не удалось открыть Google Chrome или Chromium (macOS)

Установите Google Chrome в папку **Программы** (`/Applications/Google Chrome.app`) или установите
встроенный Chromium от Playwright командой:

```bash
.venv/bin/python -m playwright install chromium
```

### Перенос остановился

Не удаляйте папку `data`. Повторите ту же команду полного переноса — она продолжит работу
по сохранённому журналу.

## Проверка проекта после изменения кода

Этот раздел нужен только разработчику:

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check .
```

**macOS (Терминал):**

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check .
```
