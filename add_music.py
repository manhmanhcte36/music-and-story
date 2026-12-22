#!/usr/bin/env python3
"""Thêm phát nhạc MP3 từ thẻ nhớ cho xiaozhi-esp32 v2.6.0, board lcdwiki-es3c35p.
Chạy ở thư mục gốc mã nguồn: python add_music.py"""
import json, pathlib

B = pathlib.Path("main/boards/lcdwiki-es3c35p")

def edit(path, old, new):
    p = pathlib.Path(path)
    s = p.read_text(encoding="utf-8")
    if s.count(old) != 1:
        raise SystemExit(f"Khong sua duoc {path}: khong tim thay {old!r}")
    p.write_text(s.replace(old, new), encoding="utf-8")

(B / "sd_music.h").write_text("#pragma once\nvoid InitializeSdMusic();\n", encoding="utf-8")

(B / "sd_music.cc").write_text(r'''#include "sd_music.h"
#include "application.h"
#include "board.h"
#include "display/display.h"
#include "mcp_server.h"

#include <dirent.h>
#include <driver/sdmmc_host.h>
#include <esp_ae_rate_cvt.h>
#include <esp_audio_dec_default.h>
#include <esp_audio_simple_dec.h>
#include <esp_audio_simple_dec_default.h>
#include <esp_log.h>
#include <esp_random.h>
#include <esp_vfs_fat.h>
#include <sdmmc_cmd.h>
#include <strings.h>

#include <algorithm>
#include <atomic>
#include <cctype>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <string>
#include <vector>

#define TAG "SdMusic"
#define MUSIC_DIR "/sdcard/music"

namespace {

std::mutex mtx;
std::vector<std::string> playlist;  // ten file
int current = 0;
std::atomic<uint32_t> request{0};   // tang len = co yeu cau moi (phat hoac dung)
std::atomic<bool> want_play{false};
TaskHandle_t task_handle = nullptr;
bool mounted = false;

bool Mount() {
    if (mounted) return true;
    sdmmc_host_t host = SDMMC_HOST_DEFAULT();
    sdmmc_slot_config_t slot = SDMMC_SLOT_CONFIG_DEFAULT();
    slot.width = 4;
    slot.clk = GPIO_NUM_5;
    slot.cmd = GPIO_NUM_4;
    slot.d0 = GPIO_NUM_6;
    slot.d1 = GPIO_NUM_7;
    slot.d2 = GPIO_NUM_2;
    slot.d3 = GPIO_NUM_3;
    slot.flags |= SDMMC_SLOT_FLAG_INTERNAL_PULLUP;
    esp_vfs_fat_sdmmc_mount_config_t cfg = {};
    cfg.max_files = 3;
    cfg.allocation_unit_size = 16 * 1024;
    sdmmc_card_t* card = nullptr;
    esp_err_t err = esp_vfs_fat_sdmmc_mount("/sdcard", &host, &slot, &cfg, &card);
    if (err != ESP_OK) ESP_LOGE(TAG, "Mount SD failed: %s", esp_err_to_name(err));
    mounted = (err == ESP_OK);
    return mounted;
}

// Bo dau tieng Viet, chu thuong, bo ky tu thua (ho tro ca Unicode dung san va to hop)
std::string Normalize(const std::string& s) {
    static const struct { char base; const char32_t* chars; } groups[] = {
        {'a', U"àáảãạăằắẳẵặâầấẩẫậÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬ"},
        {'e', U"èéẻẽẹêềếểễệÈÉẺẼẸÊỀẾỂỄỆ"},
        {'i', U"ìíỉĩịÌÍỈĨỊ"},
        {'o', U"òóỏõọôồốổỗộơờớởỡợÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢ"},
        {'u', U"ùúủũụưừứửữựÙÚỦŨỤƯỪỨỬỮỰ"},
        {'y', U"ỳýỷỹỵỲÝỶỸỴ"},
        {'d', U"đĐ"},
    };
    std::string out;
    for (size_t i = 0; i < s.size();) {
        uint8_t c = s[i];
        int n = c < 0x80 ? 1 : (c >> 5) == 6 ? 2 : (c >> 4) == 14 ? 3 : 4;
        char32_t cp = n == 1 ? c : c & (0x7F >> n);
        for (int k = 1; k < n && i + k < s.size(); k++) cp = (cp << 6) | (s[i + k] & 0x3F);
        i += n;
        if (cp < 0x80) {
            if (isalnum((int)cp)) out += (char)tolower((int)cp);
            continue;
        }
        for (auto& g : groups) {
            if (std::u32string(g.chars).find(cp) != std::u32string::npos) {
                out += g.base;
                break;
            }
        }
    }
    return out;
}

bool Scan() {
    if (!Mount()) return false;
    DIR* dir = opendir(MUSIC_DIR);
    if (dir == nullptr) return false;
    playlist.clear();
    while (auto* e = readdir(dir)) {
        std::string name = e->d_name;
        if (name.size() > 4 && name[0] != '.' &&
            strcasecmp(name.c_str() + name.size() - 4, ".mp3") == 0) {
            playlist.push_back(name);
        }
    }
    closedir(dir);
    std::sort(playlist.begin(), playlist.end());
    return !playlist.empty();
}

std::string Title(const std::string& file) { return file.substr(0, file.size() - 4); }

void Start(int index) {  // goi khi dang giu mtx
    current = index;
    want_play = true;
    request++;
    xTaskNotifyGive(task_handle);
}

// Doi AI noi xong roi dong cuoc tro chuyen
bool WaitForIdle(uint32_t id) {
    auto& app = Application::GetInstance();
    int listening_ms = 0;
    for (int t = 0; t < 40000; t += 200) {
        if (id != request) return false;
        auto state = app.GetDeviceState();
        if (state == kDeviceStateIdle) return true;
        listening_ms = state == kDeviceStateListening ? listening_ms + 200 : 0;
        if (listening_ms >= 4000) {
            app.ToggleChatState();  // dang nghe -> dong kenh, ve che do cho
            listening_ms = 0;
        }
        vTaskDelay(pdMS_TO_TICKS(200));
    }
    return false;
}

// Tra ve true neu phat het bai, false neu bi ngat hoac loi
bool PlayFile(const std::string& path, uint32_t id) {
    auto& app = Application::GetInstance();
    auto codec = Board::GetInstance().GetAudioCodec();
    FILE* f = fopen(path.c_str(), "rb");
    if (f == nullptr) return false;

    // Bo qua the ID3v2 (anh bia...)
    uint8_t h[10];
    long start = 0;
    if (fread(h, 1, 10, f) == 10 && memcmp(h, "ID3", 3) == 0) {
        start = 10 + ((h[6] & 0x7F) << 21 | (h[7] & 0x7F) << 14 | (h[8] & 0x7F) << 7 | (h[9] & 0x7F));
    }
    fseek(f, start, SEEK_SET);

    esp_audio_simple_dec_cfg_t cfg = {};
    cfg.dec_type = ESP_AUDIO_SIMPLE_DEC_TYPE_MP3;
    esp_audio_simple_dec_handle_t dec = nullptr;
    if (esp_audio_simple_dec_open(&cfg, &dec) != ESP_AUDIO_ERR_OK) {
        fclose(f);
        return false;
    }

    std::vector<uint8_t> in(4096), pcm(8192);
    std::vector<int16_t> mono, resampled;
    esp_ae_rate_cvt_handle_t cvt = nullptr;
    uint32_t cvt_rate = 0;
    bool ok = true, eof = false;

    while (ok && !eof) {
        size_t len = fread(in.data(), 1, in.size(), f);
        eof = len < in.size();
        esp_audio_simple_dec_raw_t raw = {};
        raw.buffer = in.data();
        raw.len = len;
        raw.eos = eof;
        while (ok && raw.len > 0) {
            if (id != request || app.GetDeviceState() != kDeviceStateIdle) {
                ok = false;
                break;
            }
            esp_audio_simple_dec_out_t out = {};
            out.buffer = pcm.data();
            out.len = pcm.size();
            auto ret = esp_audio_simple_dec_process(dec, &raw, &out);
            if (ret == ESP_AUDIO_ERR_BUFF_NOT_ENOUGH) {
                pcm.resize(out.needed_size);
                continue;
            }
            if (ret != ESP_AUDIO_ERR_OK) {
                ESP_LOGE(TAG, "Decode error %d", ret);
                ok = false;
                break;
            }
            raw.buffer += raw.consumed;
            raw.len -= raw.consumed;
            if (out.decoded_size == 0) {
                if (raw.consumed == 0) break;
                continue;
            }
            esp_audio_simple_dec_info_t info = {};
            esp_audio_simple_dec_get_info(dec, &info);
            if (info.channel == 0 || info.sample_rate == 0) continue;

            auto* s = reinterpret_cast<int16_t*>(pcm.data());
            size_t frames = out.decoded_size / sizeof(int16_t) / info.channel;
            mono.resize(frames);
            for (size_t i = 0; i < frames; i++) {
                mono[i] = info.channel == 2 ? (s[2 * i] + s[2 * i + 1]) / 2 : s[i];
            }

            std::vector<int16_t>* play = &mono;
            uint32_t out_rate = codec->output_sample_rate();
            if (info.sample_rate != out_rate) {
                if (cvt_rate != info.sample_rate) {
                    if (cvt) esp_ae_rate_cvt_close(cvt);
                    cvt = nullptr;
                    esp_ae_rate_cvt_cfg_t rc = {};
                    rc.src_rate = info.sample_rate;
                    rc.dest_rate = out_rate;
                    rc.channel = 1;
                    rc.bits_per_sample = ESP_AUDIO_BIT16;
                    rc.complexity = 2;
                    rc.perf_type = ESP_AE_RATE_CVT_PERF_TYPE_SPEED;
                    esp_ae_rate_cvt_open(&rc, &cvt);
                    cvt_rate = info.sample_rate;
                }
                if (cvt == nullptr) { ok = false; break; }
                uint32_t max_out = 0;
                esp_ae_rate_cvt_get_max_out_sample_num(cvt, frames, &max_out);
                resampled.resize(max_out);
                uint32_t n = max_out;
                esp_ae_rate_cvt_process(cvt, (esp_ae_sample_t)mono.data(), frames,
                                        (esp_ae_sample_t)resampled.data(), &n);
                resampled.resize(n);
                play = &resampled;
            }

            app.GetAudioService().TouchOutput();
            if (!codec->output_enabled()) codec->EnableOutput(true);
            codec->OutputData(*play);
        }
    }

    if (cvt) esp_ae_rate_cvt_close(cvt);
    esp_audio_simple_dec_close(dec);
    fclose(f);
    return ok;
}

void PlayerTask(void*) {
    while (true) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        while (want_play) {
            uint32_t id = request;
            if (!WaitForIdle(id)) {
                if (id == request) want_play = false;
                continue;
            }
            std::string file;
            {
                std::lock_guard<std::mutex> lock(mtx);
                if (playlist.empty()) { want_play = false; continue; }
                current %= playlist.size();
                file = playlist[current];
            }
            auto& app = Application::GetInstance();
            std::string title = Title(file);
            app.Schedule([title]() {
                Board::GetInstance().GetDisplay()->SetChatMessage("system", title.c_str());
            });
            bool finished = PlayFile(std::string(MUSIC_DIR) + "/" + file, id);
            std::lock_guard<std::mutex> lock(mtx);
            if (id != request) continue;  // co yeu cau moi
            if (finished && !playlist.empty()) {
                current = (current + 1) % playlist.size();
            } else {
                want_play = false;  // nguoi dung ngat hoac file loi
            }
        }
    }
}

}  // namespace

void InitializeSdMusic() {
    esp_audio_dec_register_default();
    esp_audio_simple_dec_register_default();
    xTaskCreate(PlayerTask, "sd_music", 8192, nullptr, 3, &task_handle);

    auto& mcp = McpServer::GetInstance();
    mcp.AddTool("self.music.list",
        "List songs stored on the SD card. 30 songs per page.",
        PropertyList({Property("page", kPropertyTypeInteger, 1, 1, 100)}),
        [](const PropertyList& p) -> ReturnValue {
            std::lock_guard<std::mutex> lock(mtx);
            if (!Scan()) return std::string("No SD card or no mp3 files in /music");
            std::string out = "Total " + std::to_string(playlist.size()) + " songs:\n";
            size_t first = (p["page"].value<int>() - 1) * 30;
            for (size_t i = first; i < playlist.size() && i < first + 30; i++) {
                out += Title(playlist[i]) + "\n";
            }
            return out;
        });
    mcp.AddTool("self.music.play",
        "Play music from the SD card. Use this whenever the user asks to play a song. "
        "`name` is the song title as the user said it, or empty to play any song. "
        "After calling, reply very briefly; music starts when you finish speaking.",
        PropertyList({Property("name", kPropertyTypeString, std::string(""))}),
        [](const PropertyList& p) -> ReturnValue {
            std::lock_guard<std::mutex> lock(mtx);
            if (!Scan()) return std::string("No SD card or no mp3 files in /music");
            std::string key = Normalize(p["name"].value<std::string>());
            int index = key.empty() ? static_cast<int>(esp_random() % playlist.size()) : -1;
            for (size_t i = 0; index < 0 && i < playlist.size(); i++) {
                if (Normalize(Title(playlist[i])).find(key) != std::string::npos) index = i;
            }
            if (index < 0) return std::string("Song not found. Call self.music.list to see titles.");
            Start(index);
            return "Will play: " + Title(playlist[index]);
        });
    mcp.AddTool("self.music.next", "Play the next song on the SD card.", PropertyList(),
        [](const PropertyList&) -> ReturnValue {
            std::lock_guard<std::mutex> lock(mtx);
            if (!Scan()) return false;
            Start((current + 1) % playlist.size());
            return "Will play: " + Title(playlist[current]);
        });
    mcp.AddTool("self.music.stop", "Stop the music.", PropertyList(),
        [](const PropertyList&) -> ReturnValue {
            want_play = false;
            request++;
            return true;
        });
}
''', encoding="utf-8")

board = B / "lcdwiki-es3c35p.cc"
edit(board, '#include "mcp_server.h"\n', '#include "mcp_server.h"\n#include "sd_music.h"\n')
edit(board, "        InitializeTools();\n        GetBacklight()", "        InitializeTools();\n        InitializeSdMusic();\n        GetBacklight()")
edit("main/audio/audio_service.h", "    void ResetDecoder();\n",
     "    void ResetDecoder();\n    void TouchOutput() { last_output_time_ = std::chrono::steady_clock::now(); }\n")
edit("main/CMakeLists.txt", "                        fatfs\n", "                        fatfs\n                        sdmmc\n                        esp_driver_sdmmc\n")

cfg_path = B / "config.json"
cfg = json.loads(cfg_path.read_text())
cfg["builds"][0].setdefault("sdkconfig_append", []).extend(
    ["CONFIG_FATFS_LFN_HEAP=y", "CONFIG_FATFS_API_ENCODING_UTF_8=y",
     "CONFIG_LANGUAGE_VI_VN=y",          # giao dien tieng Viet
     "CONFIG_SR_WN_WN9_NIHAOXIAOZHI_TTS=n", "CONFIG_SR_WN_WN9_HIESP=y"])  # tu danh thuc "Hi ESP"
cfg_path.write_text(json.dumps(cfg, indent=4))
print("Da them tinh nang nhac the nho.")
