rnnoise.dll — библиотека шумоподавления RNNoise
================================================

Файл rnnoise.dll в этой папке — скомпилированная для Windows x64 библиотека
RNNoise (https://github.com/xiph/rnnoise), лицензия BSD-3-Clause (см. COPYING).
Это та же библиотека, что поставляется в колесе PyPI-пакета pyrnnoise 0.4.6
(https://github.com/pengzhendong/pyrnnoise, Apache-2.0) в виде
pyrnnoise/rnnoise.dll; сам пакет pyrnnoise и его Python-зависимости в LoudPad
не входят и не используются.

LoudPad загружает библиотеку напрямую через ctypes (loudpad_audio/rnnoise.py):
rnnoise_create, rnnoise_get_frame_size, rnnoise_process_frame, rnnoise_destroy.
RNNoise обрабатывает кадры по 480 сэмплов (10 мс) моно при 48 кГц.

Исходный код RNNoise распространяется под лицензией BSD-3-Clause:
Copyright (c) 2017, Mozilla
Copyright (c) 2007-2017, Jean-Marc Valin
Copyright (c) 2005-2017, Xiph.Org Foundation
Copyright (c) 2003-2004, Mark Borgerding

Если rnnoise.dll отсутствует или не загружается, LoudPad автоматически
переключается на встроенный спектральный шумоподавитель (на NumPy).
