# SoundSense 서버를 다시 빌드해서 컨테이너를 교체합니다.
# 빌드가 실패하면 돌고 있는 컨테이너는 건드리지 않습니다.
#   .\redeploy.ps1        그냥 다시 올림
#   .\redeploy.ps1 -Rec   노드에서 오는 4채널 소리를 .\rec 폴더에 녹음하면서 올림
param([switch]$Rec)
Set-Location $PSScriptRoot

Write-Host "[1/3] 이미지 빌드" -ForegroundColor Cyan
docker build -t soundsense .
if ($LASTEXITCODE -ne 0) {
    Write-Host "빌드 실패 - 기존 컨테이너는 그대로 둡니다." -ForegroundColor Red
    exit 1
}

Write-Host "[2/3] 기존 컨테이너 제거" -ForegroundColor Cyan
docker rm -f soundsense | Out-Null

Write-Host "[3/3] 컨테이너 시작" -ForegroundColor Cyan
# 웹(/calib)에서 한 보정이 서버를 다시 올려도 남도록 보정 파일을 PC 쪽 파일에 연결합니다.
$calib = "$PSScriptRoot\tools\doa_calib.json"
if (-not (Test-Path $calib)) { Set-Content -Path $calib -Value "{}" -Encoding UTF8 }
$extra = @("-v", "${calib}:/app/tools/doa_calib.json")
# 웹 /rec 의 녹음 기능. 저장 폴더를 PC 의 rec 폴더에 연결하고, 시각은 한국 시간으로 맞춥니다.
# (-Rec 는 예전 명령과 맞추려고 남겨 둔 것입니다. 이제 항상 켜집니다.)
New-Item -ItemType Directory -Force "$PSScriptRoot\rec" | Out-Null
$extra += @("-v", "$PSScriptRoot\rec:/app/rec", "-e", "SS_REC=/app/rec", "-e", "TZ=Asia/Seoul")
# API 의 calibrated 를 true 로 보냅니다 (오프셋 없이 쓰기로 함). 끄려면 이 줄을 지우세요.
$extra += @("-e", "SS_FORCE_CALIBRATED=1")
docker run -d --name soundsense --restart unless-stopped --network host @extra soundsense
if ($LASTEXITCODE -ne 0) {
    Write-Host "컨테이너 시작 실패" -ForegroundColor Red
    exit 1
}

Write-Host "완료. 로그: docker logs -f soundsense" -ForegroundColor Green
