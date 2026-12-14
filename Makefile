ifeq ($(OS),Windows_NT)
PYTHON ?= .venv/Scripts/python.exe
else
PYTHON ?= .venv/bin/python
endif

-include local.mk
IPHONE ?=
WATCH  ?=

XCODE   = xcodebuild -project watch/SleepOSC.xcodeproj -scheme SleepOSC -allowProvisioningUpdates
APP     = build/xcode/Build/Products/Debug-iphoneos/SleepOSC.app
ARCHIVE = build/SleepOSC.xcarchive

.PHONY: help venv run host phone install upload clean

help:
	@echo "Host program"
	@echo "  make venv      create .venv with everything needed to run and package"
	@echo "  make run       run server.py with the window, logging every epoch"
	@echo "  make host      package it: dist/SleepOSC.app (macOS) or dist/SleepOSC.exe (Windows)"
	@echo "Apple Watch / iPhone (macOS)"
	@echo "  make phone     build the iPhone app with the watch app inside"
	@echo "  make install   build, then install on IPHONE=<udid> WATCH=<udid> (or set them in local.mk)"
	@echo "  make upload    next build number, archive, upload to App Store Connect"
	@echo "  make clean     delete build/ and dist/"

venv:
	python3 -m venv .venv
	$(PYTHON) -m pip install -r requirements.txt -r requirements-build.txt

run:
	$(PYTHON) server.py -v

host:
	$(PYTHON) -m PyInstaller --noconfirm --distpath dist --workpath build/pyinstaller packaging/SleepOSC.spec

phone:
	@test -n "$(IPHONE)" || { echo "set IPHONE=<udid>"; exit 1; }
	$(XCODE) -configuration Debug -destination "id=$(IPHONE)" -derivedDataPath build/xcode build

install: phone
	@test -n "$(WATCH)" || { echo "set WATCH=<udid>"; exit 1; }
	xcrun devicectl device install app --device $(IPHONE) "$(APP)"
	xcrun devicectl device install app --device $(WATCH) "$(APP)/Watch/SleepOSC Watch App.app"

upload:
	perl -i -pe 's/(CURRENT_PROJECT_VERSION = )(\d+)/$$1.($$2+1)/e' watch/SleepOSC.xcodeproj/project.pbxproj
	@grep -m1 -o "CURRENT_PROJECT_VERSION = [0-9]*" watch/SleepOSC.xcodeproj/project.pbxproj
	rm -rf $(ARCHIVE) build/export
	$(XCODE) -configuration Release -destination generic/platform=iOS -archivePath $(ARCHIVE) archive
	xcodebuild -exportArchive -archivePath $(ARCHIVE) -exportOptionsPlist watch/Config/ExportOptions.plist \
		-exportPath build/export -allowProvisioningUpdates

clean:
	rm -rf build dist
