#!/bin/sh
# ESC-50 에서 울음 / 헷갈리는 소리를 받아옵니다
cd "$(dirname "$0")"
BASE=https://github.com/karolpiczak/ESC-50/raw/master/audio
get() {  # 클래스, 개수, 폴더
  awk -F, -v c="$1" '$4==c{print $1}' esc50.csv | head -"$2" | while read f; do
    [ -s "$3/$f" ] || curl -sL --max-time 120 -o "$3/$f" "$BASE/$f"
  done
  echo "$1 -> $3  ($(ls "$3" | wc -l)개 누적)"
}
get crying_baby     40 cry
get laughing        40 noncry
get coughing        20 noncry
get sneezing        20 noncry
get footsteps       10 noncry
get door_wood_knock 10 noncry
echo "완료: cry $(ls cry | wc -l) / noncry $(ls noncry | wc -l)"
