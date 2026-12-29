# Сборка LoudPad

Здесь лежит всё для сборки автономного Windows-установщика. Пользователю не
нужны Python, ffmpeg, Visual C++ Redistributable или виртуальная машина: он
запускает один `LoudPad-Setup-1.2.1.exe`.

## Быстрая сборка

Требования: Windows 10/11 x64, Python 3.10+ x64 в `PATH`, интернет при первой
сборке (для ffmpeg и, при необходимости, Inno Setup 6).

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build.ps1
```

Скрипт сам:

1. проверит Python и при необходимости поставит `requirements.txt`, PyInstaller и Pillow;
2. скачает `ffmpeg-release-essentials.zip` с gyan.dev и положит `ffmpeg.exe`,
   `LICENSE.txt`, `README.txt` в `packaging\ffmpeg`;
3. сгенерирует иконку и картинки мастера (`make_assets.py`);
4. соберёт `dist\LoudPad\LoudPad.exe` через PyInstaller (вместе с пакетом
   `loudpad_audio\` и `rnnoise\rnnoise.dll`);
5. соберёт `dist\LoudPad-Setup-1.2.1.exe` через Inno Setup 6;
6. упакует портативную сборку `dist\LoudPad-1.2.1-portable.zip`
   (`LoudPad\`, `vbcable\`, `README.md`, `CHANGELOG.md`).

Готовые файлы: **`dist\LoudPad-Setup-1.2.1.exe`** и
**`dist\LoudPad-1.2.1-portable.zip`**. Они публикуются в
[GitHub Releases](https://github.com/vwagq/loudpad/releases/latest); в git
большие бинарники (`dist\`, `ffmpeg.exe`) не входят.

## Что важно знать о сборке

- **PyInstaller, onedir, без UPX.** `LoudPad.exe` + папка `_internal` содержат
  Python 3.13, PyQt6, numpy, sounddevice (PortAudio), soundfile (libsndfile),
  scipy (ускорение эквалайзера; при отсутствии scipy работает запасной
  pure-Python фильтр) и встроенный `_internal\ffmpeg\ffmpeg.exe`. Onedir выбран
  специально: быстрый старт и меньше ложных срабатываний антивирусов, чем у
  onefile. Пакет `loudpad_audio\` перечислен в `hiddenimports` спецификации.
- **RNNoise.** `rnnoise\rnnoise.dll` (BSD-3-Clause, собран из пакета pyrnnoise
  0.4.6) и файлы `COPYING` / `README.txt` копируются в `_internal\rnnoise\`.
  Приложение ищет DLL через `sys._MEIPASS\rnnoise\rnnoise.dll`. Если файл
  отсутствует, сборка всё равно проходит (в логе PyInstaller будет
  предупреждение), а LoudPad автоматически использует встроенное спектральное
  шумоподавление. Без `rnnoise.dll` в установщик не попадут лицензионные
  тексты RNNoise.
- **manifest `requireAdministrator`.** Как и исходный `start.bat`, установленный
  `LoudPad.exe` запрашивает права администратора: иначе глобальные горячие
  клавиши не работают в играх, запущенных от админа, и могут не применяться
  некоторые операции со звуком. Для отладочной сборки без UAC можно временно
  выставить `LOUDPAD_UAC_ADMIN=0` перед запуском PyInstaller (в релиз не входит).
- **Пути.** В исходниках данные лежат рядом с `loudpad.py`; в frozen-сборке
  `loudpad.py` определяет `sys.frozen` и переносит `pads.json`, `sounds\` и
  `loudpad.log` в `%LOCALAPPDATA%\LoudPad`. Переменная `LOUDPAD_DATA_DIR`
  переопределяет папку данных (используется автотестами).
- **ffmpeg.** В frozen-сборке `_ffmpeg_executable()` сначала ищет встроенный
  `ffmpeg.exe` в `_internal\ffmpeg`, затем в системе. Поэтому M4A/AAC/WMA
  работают на чистой машине без установленного ffmpeg. В установщик входят
  `LICENSE.txt` и `README.txt` ffmpeg (GPL/LGPL-условия сборки Gyan.dev).
- **VB-CABLE.** Официальный пакет `vbcable\` (Driver Pack 46, NOV 2026;
  `VBCABLE_Driver_Pack46.zip`, SHA-256
  `BC44E8974191A5A2427D6C979E2DAB08DBB09925F3F435DFA2F0BA3E45B6EB90`) кладётся в
  `{app}\vbcable` без изменений. Его лицензия разрешает распространение пакета
  «as is», но запрещает встраивать установку драйвера в чужой установщик без
  согласия автора. Поэтому LoudPad не ставит драйвер в тихом режиме: на
  последней странице мастера есть отдельная галочка, запускающая родной
  `VBCABLE_Setup_x64.exe`, плюс ярлык в меню «Пуск». Пользователь сам нажимает
  `Install Driver` и перезагружает ПК. После установки драйвера галочка и ярлык
  скрываются (проверка службы `VBAudioVACMME` / `VBAudioVACWDM`).
- **Данные пользователя.** Установщик и деинсталлятор не трогают
  `%LOCALAPPDATA%\LoudPad` — звуки и настройки (включая выбранную тему
  оформления) переживают обновление и удаление.
- **Обновление поверх прошлых версий.** `AppId` в `LoudPad.iss` не менялся
  (`{{6D7E0E0A-3B1E-4F4C-9E0C-2B8A4C1D5F77}}`), поэтому установщик 1.2.1
  ставится поверх 1.0.0–1.2.0 как обновление: `CloseApplications=yes`
  закрывает запущенный LoudPad, файлы перезаписываются с `ignoreversion`, ярлыки
  и данные пользователя сохраняются. На чистой машине установка проходит так же.
  Формат `pads.json` — 4 (раздел `"mixer"`); при первом запуске 1.2.1 старые
  настройки версий 2 и 3 мигрируют автоматически, перед миграцией создаётся
  резервная копия `pads.json.bak-vN` (из 1.2.0 миграция не требуется).
- **Темы оформления.** Палитры `dark` / `light` / `winter` и QSS находятся в
  начале блока «Оформление» в `loudpad.py`; режим `system` определяет тему
  Windows через реестр (`AppsUseLightTheme`). Тема хранится в `pads.json`
  (`theme`, `winter_promo_seen`; версия формата — 4).
- **Inno Setup.** `PrivilegesRequired=admin` (обычная установка в
  `Program Files\LoudPad`), но разрешён `/CURRENTUSER` для установки без прав
  администратора (например, для автотестов). `shellexec runascurrentuser` на
  последней странице позволяет сразу запустить LoudPad и установщик VB-CABLE из
  уже поднятого установщика, без ошибки 740.
- **Подпись кода.** Сертификат не используется, поэтому SmartScreen может
  показать «Неизвестный издатель». Для подписи добавьте в `[Setup]` директиву
  `SignTool` и настройте `signtool` в Inno Setup; для exe — `codesign_identity`
  в spec или подпись после PyInstaller.

## Версия

Сейчас версия `1.2.1` (обновлён встроенный пакет VB-CABLE до Driver Pack 46;
микшер: голос микрофона + звуки слотов в виртуальный микрофон, обработка голоса,
RNNoise, мониторинг, автопереключение микрофона Windows). При её изменении
обновите:

- `APP_VERSION` в `loudpad.py`;
- `filevers`, `prodvers`, `FileVersion`, `ProductVersion` в `version_info.txt`;
- значение по умолчанию `AppVersion` в `LoudPad.iss`;
- `-Version` в вызове `build.ps1` (или аргумент `-Version 1.2.2`);
- упоминания версии в `README.md`, `CHANGELOG.md` и `packaging/README.md`.

## Проверка сборки

Минимальный чек-лист после изменений:

1. `python -m unittest discover -s tests` — все тесты проходят;
2. `python -m PyInstaller ... packaging\loudpad.spec` завершился без ошибок;
   в `dist\LoudPad\_internal\rnnoise\` есть `rnnoise.dll`, `COPYING`, `README.txt`;
3. `ISCC.exe /DAppVersion=1.2.1 packaging\LoudPad.iss` завершился без ошибок;
4. установка без прав администратора:
   `LoudPad-Setup-1.2.1.exe /CURRENTUSER /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /DIR="<временная папка>"`;
5. в установленной папке есть `LoudPad.exe`, `_internal\ffmpeg\ffmpeg.exe`,
   `_internal\rnnoise\rnnoise.dll`, `_internal\scipy\`, `vbcable\VBCABLE_Setup_x64.exe`,
   `vbcable\VBCABLE_Driver_Pack46.zip` (SHA-256 `BC44E8974191A5A2427D6C979E2DAB08DBB09925F3F435DFA2F0BA3E45B6EB90`),
   `README.md`;
6. запуск установленного `LoudPad.exe`: окно открывается (вкладки «Звуковая
   панель» и «Микшер»), выбирается виртуальный кабель, слоты и настройки
   сохраняются в `%LOCALAPPDATA%\LoudPad`; на вкладке «Микшер» в диагностике
   видно, что RNNoise доступен;
7. воспроизведение WAV/MP3/FLAC/OGG и M4A/WMA (через встроенный ffmpeg)
   слышно в виртуальном кабеле; глобальная клавиша срабатывает при свёрнутом окне;
8. микшер: при включённом микрофоне без единого играющего слота голос идёт в
   виртуальный кабель; NS / гейт / EQ / компрессор включаются и выключаются без
   перезапуска; лимитер не пропускает пик выше потолка; мониторинг по умолчанию
   выключен, виртуальный кабель и текущий выход отсутствуют в списке устройств
   мониторинга;
9. микрофон Windows по умолчанию: при включённой галочке автопереключения все
   три роли (обычные приложения, мультимедиа, связь) переводятся на виртуальный
   микрофон, при выходе возвращаются прежние устройства; после аварийного
   завершения (диспетчер задач) сессия `device_session.json` восстанавливается
   при следующем запуске; ручной выбор пользователя не перезаписывается;
10. темы в `Настройки → Внешний вид` переключаются и сохраняются в `pads.json`,
    зимняя тема показывает снег и сугробы; при первом запуске один раз
    появляется предложение зимней темы; кнопка «Профиль на GitHub ↗» открывает
    <https://github.com/vwagq>;
11. обновление поверх установленной 1.1.0 (или 1.2.0): запуск `LoudPad-Setup-1.2.1.exe`
    заменяет файлы, сохраняя `%LOCALAPPDATA%\LoudPad`; при первом запуске
    создаётся `pads.json.bak-v3` и настройки слотов сохраняются;
12. удаление через `unins000.exe /VERYSILENT`: папка программы и ярлыки удалены,
    `%LOCALAPPDATA%\LoudPad` на месте.

## Файлы

| Файл | Назначение |
|---|---|
| `build.ps1` | Автоматическая сборка всего установщика |
| `loudpad.spec` | Спецификация PyInstaller (onedir, ffmpeg, иконка, версия, UAC) |
| `LoudPad.iss` | Скрипт Inno Setup 6 (русский мастер, ярлыки, VB-CABLE) |
| `version_info.txt` | Ресурс версии для `LoudPad.exe` |
| `make_assets.py` | Генерация `assets\loudpad.ico` и картинок мастера в лаймовой палитре |
| `assets\` | Иконка и BMP для мастера установки |
| `ffmpeg\` | Встроенный `ffmpeg.exe` + лицензия и README |
| `cache\` | Кэш сборки (ffmpeg-архив, локальный Inno Setup) — можно удалять |
