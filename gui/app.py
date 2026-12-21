import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext
import threading
import logging
import json
import sys
import os

# Adjust path if needed
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config

class LogHandler(logging.Handler):
    def __init__(self, text_widget):
        super().__init__()
        self.text_widget = text_widget

    def emit(self, record):
        msg = self.format(record)
        def append():
            self.text_widget.configure(state='normal')
            self.text_widget.insert(tk.END, msg + '\n')
            self.text_widget.configure(state='disabled')
            self.text_widget.yview(tk.END)
        self.text_widget.after(0, append)

SETTINGS_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "settings.json"
)

class AutoLoginApp:
    def __init__(self, root):
        self.root = root
        app_ver = config.get_app_version() if hasattr(config, "get_app_version") else getattr(config, "APP_VERSION", "V 1.0.1")
        self.root.title(f"Auto Login & Register Tool - {app_ver}")
        _gui_geom = "830x880"
        try:
            from utils.screens import auto_rect
            _r = auto_rect()
            if _r:
                _gui_geom = f"830x880+{_r['x']}+{_r['y']}"
        except Exception:
            pass
        self.root.geometry(_gui_geom)
        
        self.stop_flag = threading.Event()
        self.processing_thread = None
        self.process_func = None  # Sẽ được set từ main.py
        
        # Khai báo SỚM: tab Reg Gmail dùng biến này khi dựng widget.
        self.fwd_mail_var = tk.BooleanVar(
            value=bool(getattr(config, "GMAIL_FORWARDING_ENABLED", True))
        )

        self._create_widgets()
        self._load_settings()  # Load settings đã lưu
        
        # Lưu settings khi đóng cửa sổ
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        
    def _create_widgets(self):
        main_frame = ttk.Frame(self.root, padding="10")
        main_frame.pack(fill=tk.BOTH, expand=True)
        
        # Google Sheet URL
        ttk.Label(main_frame, text="Google Sheet URL:").grid(row=0, column=0, sticky=tk.W, pady=2)
        self.entry_sheet_url = ttk.Entry(main_frame, width=50)
        self.entry_sheet_url.insert(0, getattr(config, 'GOOGLE_SHEET_URL', ''))
        self.entry_sheet_url.grid(row=0, column=1, columnspan=2, sticky=tk.EW, pady=2)
        
        # Sheet Name
        ttk.Label(main_frame, text="Sheet Name:").grid(row=1, column=0, sticky=tk.W, pady=2)
        self.entry_sheet_name = ttk.Entry(main_frame, width=50)
        self.entry_sheet_name.insert(0, getattr(config, 'SHEET_NAME', ''))
        self.entry_sheet_name.grid(row=1, column=1, columnspan=2, sticky=tk.EW, pady=2)
        
        # Rows
        ttk.Label(main_frame, text="From Row:").grid(row=2, column=0, sticky=tk.W, pady=2)
        row_frame = ttk.Frame(main_frame)
        row_frame.grid(row=2, column=1, columnspan=2, sticky=tk.W, pady=2)
        
        self.entry_start_row = ttk.Entry(row_frame, width=10)
        self.entry_start_row.insert(0, str(getattr(config, 'START_ROW', 2)))
        self.entry_start_row.pack(side=tk.LEFT)
        
        ttk.Label(row_frame, text=" To Row:").pack(side=tk.LEFT, padx=5)
        self.entry_end_row = ttk.Entry(row_frame, width=10)
        self.entry_end_row.insert(0, str(getattr(config, 'END_ROW', 10)))
        self.entry_end_row.pack(side=tk.LEFT)

        ttk.Label(row_frame, text="   Số luồng:").pack(side=tk.LEFT, padx=5)
        self.entry_threads = ttk.Entry(row_frame, width=6)
        self.entry_threads.insert(0, str(getattr(config, 'MAX_THREADS', 4)))
        self.entry_threads.pack(side=tk.LEFT)
        
        # Service Account File
        ttk.Label(main_frame, text="Service Account JSON:").grid(row=3, column=0, sticky=tk.W, pady=2)
        self.entry_sa = ttk.Entry(main_frame, width=40)
        self.entry_sa.insert(0, getattr(config, 'GOOGLE_SERVICE_ACCOUNT_FILE', ''))
        self.entry_sa.grid(row=3, column=1, sticky=tk.EW, pady=2)
        ttk.Button(main_frame, text="Browse", command=self._browse_sa).grid(row=3, column=2, padx=5, pady=2)

        # Trình duyệt quản lý profile: APTMBrowser (mặc định) | GemLogin
        ttk.Label(main_frame, text="Trình duyệt:").grid(row=4, column=0, sticky=tk.W, pady=2)
        browser_frame = ttk.Frame(main_frame)
        browser_frame.grid(row=4, column=1, columnspan=2, sticky=tk.W, pady=2)
        _default_browser = str(getattr(config, "BROWSER_PROVIDER", "aptmbrowser") or "aptmbrowser").strip().lower()
        if _default_browser == "shardbrowser":
            _default_browser = "aptmbrowser"
        if _default_browser not in ("aptmbrowser", "gemlogin"):
            _default_browser = "aptmbrowser"
        self.browser_provider_var = tk.StringVar(value=_default_browser)
        ttk.Radiobutton(
            browser_frame,
            text="APTMBrowser (mặc định)",
            variable=self.browser_provider_var,
            value="aptmbrowser",
            command=self._update_browser_hint,
        ).pack(side=tk.LEFT)
        ttk.Radiobutton(
            browser_frame,
            text="GemLogin",
            variable=self.browser_provider_var,
            value="gemlogin",
            command=self._update_browser_hint,
        ).pack(side=tk.LEFT, padx=(16, 12))
        self.fast_white_captcha_var = tk.BooleanVar(
            value=bool(getattr(config, "FAST_WHITE_CAPTCHA_HEADLESS", True))
        )
        self.chk_fast_white_captcha = ttk.Checkbutton(
            browser_frame,
            text="Check captcha trắng nhanh (Headless CDP)",
            variable=self.fast_white_captcha_var,
        )
        self.chk_fast_white_captcha.pack(side=tk.LEFT, padx=(6, 10))
        self.lbl_browser_hint = ttk.Label(browser_frame, text="", foreground="#555555")
        self.lbl_browser_hint.pack(side=tk.LEFT)
        self._update_browser_hint()
        
        # Separator & Notebook Tabs (Tab 1: Reg Clone | Tab 2: Reg Gmail | Tab 3: Reg Fone)
        ttk.Separator(main_frame, orient=tk.HORIZONTAL).grid(row=5, column=0, columnspan=3, sticky=tk.EW, pady=(8, 6))

        self.notebook = ttk.Notebook(main_frame)
        self.notebook.grid(row=6, column=0, columnspan=3, sticky=tk.EW, pady=2)

        tab_clone = ttk.Frame(self.notebook, padding="10")
        tab_gmail = ttk.Frame(self.notebook, padding="10")
        tab_fone = ttk.Frame(self.notebook, padding="10")
        self.notebook.add(tab_clone, text="   Reg Clone   ")
        self.notebook.add(tab_gmail, text="   Reg Gmail   ")
        self.notebook.add(tab_fone, text="   Reg Fone   ")

        # ==========================================================
        # TAB 1: REG CLONE (Facebook + Hotmail + Shopee Affiliate)
        # ==========================================================
        self.cb_vars = {}

        # Bước 1: Login Facebook (+ tuỳ chọn Không login bằng Cookie và Bỏ qua Captcha)
        self.cb_vars[1] = tk.BooleanVar(value=False)
        self.fb_no_cookie_var = tk.BooleanVar(value=False)
        self.fb_skip_captcha_var = tk.BooleanVar(value=False)
        fb_row_frame = ttk.Frame(tab_clone)
        fb_row_frame.pack(fill=tk.X, anchor=tk.W, pady=2)
        ttk.Checkbutton(
            fb_row_frame, text="1. Login Facebook", variable=self.cb_vars[1]
        ).pack(side=tk.LEFT)
        ttk.Checkbutton(
            fb_row_frame,
            text="Không login bằng Cookie (dùng ID + Pass)",
            variable=self.fb_no_cookie_var,
            command=self._on_fb_no_cookie_change,
        ).pack(side=tk.LEFT, padx=(16, 0))
        ttk.Checkbutton(
            fb_row_frame,
            text="Bỏ qua Captcha",
            variable=self.fb_skip_captcha_var,
            command=self._on_fb_skip_captcha_change,
        ).pack(side=tk.LEFT, padx=(16, 0))

        # Bước 2: Login tài khoản Shopee PH / MY / ID / VN bằng Facebook
        self.cb_vars[2] = tk.BooleanVar(value=False)
        self.shopee_region_var = tk.StringVar(value="Shopee.PH")
        shopee_row_frame = ttk.Frame(tab_clone)
        shopee_row_frame.pack(fill=tk.X, anchor=tk.W, pady=2)
        ttk.Checkbutton(
            shopee_row_frame,
            text="2. Login tài khoản Shopee bằng Facebook:",
            variable=self.cb_vars[2],
        ).pack(side=tk.LEFT)
        ttk.Radiobutton(
            shopee_row_frame,
            text="Shopee.PH",
            variable=self.shopee_region_var,
            value="Shopee.PH",
        ).pack(side=tk.LEFT, padx=(12, 6))
        ttk.Radiobutton(
            shopee_row_frame,
            text="Shopee MY",
            variable=self.shopee_region_var,
            value="Shopee MY",
        ).pack(side=tk.LEFT, padx=6)
        ttk.Radiobutton(
            shopee_row_frame,
            text="Shopee ID",
            variable=self.shopee_region_var,
            value="Shopee ID",
        ).pack(side=tk.LEFT, padx=6)
        ttk.Radiobutton(
            shopee_row_frame,
            text="Shopee VN",
            variable=self.shopee_region_var,
            value="Shopee VN",
        ).pack(side=tk.LEFT, padx=6)
        ttk.Radiobutton(
            shopee_row_frame,
            text="Shopee TH",
            variable=self.shopee_region_var,
            value="Shopee TH",
        ).pack(side=tk.LEFT, padx=6)

        # Bước 3: Tách thành 3 tùy chọn độc lập: Login Hotmail - Đổi Pass - Thay Mail khôi phục
        self.cb_vars[3] = tk.BooleanVar(value=False)
        self.hotmail_change_pass_var = tk.BooleanVar(value=False)
        self.hotmail_change_recovery_var = tk.BooleanVar(value=False)
        self.hotmail_recovery_domain_var = tk.StringVar(value="nguyenmaucole.io.vn")
        hotmail_row_frame = ttk.Frame(tab_clone)
        hotmail_row_frame.pack(fill=tk.X, anchor=tk.W, pady=2)
        ttk.Checkbutton(
            hotmail_row_frame,
            text="3. Login Hotmail",
            variable=self.cb_vars[3],
        ).pack(side=tk.LEFT)
        ttk.Checkbutton(
            hotmail_row_frame,
            text="Đổi Pass",
            variable=self.hotmail_change_pass_var,
        ).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Checkbutton(
            hotmail_row_frame,
            text="Thay Mail khôi phục về:",
            variable=self.hotmail_change_recovery_var,
        ).pack(side=tk.LEFT, padx=(12, 4))
        ttk.Radiobutton(
            hotmail_row_frame,
            text="@nguyenmaucole.io.vn",
            variable=self.hotmail_recovery_domain_var,
            value="nguyenmaucole.io.vn",
        ).pack(side=tk.LEFT, padx=4)
        ttk.Radiobutton(
            hotmail_row_frame,
            text="@fviainboxes.com",
            variable=self.hotmail_recovery_domain_var,
            value="fviainboxes.com",
        ).pack(side=tk.LEFT, padx=4)

        # Bước 4: Thêm Email forwarding (chọn @nguyenmaucole.io.vn, @fviainboxes.com hoặc admin@nguyenmaucole.io.vn)
        self.cb_vars[4] = tk.BooleanVar(value=False)
        self.hotmail_forwarding_domain_var = tk.StringVar(value="nguyenmaucole.io.vn")
        forwarding_row_frame = ttk.Frame(tab_clone)
        forwarding_row_frame.pack(fill=tk.X, anchor=tk.W, pady=2)
        ttk.Checkbutton(
            forwarding_row_frame,
            text="4. Thêm Email forwarding về:",
            variable=self.cb_vars[4],
        ).pack(side=tk.LEFT)
        ttk.Radiobutton(
            forwarding_row_frame,
            text="@nguyenmaucole.io.vn",
            variable=self.hotmail_forwarding_domain_var,
            value="nguyenmaucole.io.vn",
        ).pack(side=tk.LEFT, padx=6)
        ttk.Radiobutton(
            forwarding_row_frame,
            text="@fviainboxes.com",
            variable=self.hotmail_forwarding_domain_var,
            value="fviainboxes.com",
        ).pack(side=tk.LEFT, padx=6)
        ttk.Radiobutton(
            forwarding_row_frame,
            text="admin@nguyenmaucole.io.vn",
            variable=self.hotmail_forwarding_domain_var,
            value="admin@nguyenmaucole.io.vn",
        ).pack(side=tk.LEFT, padx=6)

        # Bước 5: Reg aff Shopee theo thị trường chọn ở bước 2
        self.cb_vars[5] = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            tab_clone,
            text="5. Reg Aff Shopee theo thị trường chọn ở bước 2",
            variable=self.cb_vars[5],
        ).pack(fill=tk.X, anchor=tk.W, pady=2)

        # Bước 6: Đổi Pass Shopee + Bước 7: Check captcha trắng
        self.cb_vars[6] = tk.BooleanVar(value=False)
        self.cb_vars[7] = tk.BooleanVar(value=False)
        clone_step67_frame = ttk.Frame(tab_clone)
        clone_step67_frame.pack(fill=tk.X, anchor=tk.W, pady=(2, 4))
        ttk.Checkbutton(
            clone_step67_frame,
            text="6. Đổi Pass Shopee",
            variable=self.cb_vars[6],
        ).pack(side=tk.LEFT)
        ttk.Checkbutton(
            clone_step67_frame,
            text="7. Check captcha trắng (ghi cột C)",
            variable=self.cb_vars[7],
        ).pack(side=tk.LEFT, padx=(24, 0))

        # Hotmail & Shopee password (cùng 1 hàng trong Tab Reg Clone)
        clone_pass_frame = ttk.Frame(tab_clone)
        clone_pass_frame.pack(fill=tk.X, anchor=tk.W, pady=(6, 2))
        ttk.Label(clone_pass_frame, text="New Hotmail Password:").pack(side=tk.LEFT)
        self.entry_hotmail_pass = ttk.Entry(clone_pass_frame, width=18)
        self.entry_hotmail_pass.insert(0, getattr(config, 'NEW_HOTMAIL_PASSWORD', 'Khoa01@@c'))
        self.entry_hotmail_pass.pack(side=tk.LEFT, padx=(6, 0))

        ttk.Label(clone_pass_frame, text="Pass mới Shopee:").pack(side=tk.LEFT, padx=(18, 5))
        self.entry_shopee_pass = ttk.Entry(clone_pass_frame, width=18)
        self.entry_shopee_pass.insert(0, getattr(config, 'NEW_SHOPEE_PASSWORD', 'Khoa01@c'))
        self.entry_shopee_pass.pack(side=tk.LEFT)

        # ==========================================================
        # TAB 2: REG GMAIL (Gmail Forwarding + Shopee Affiliate)
        # ==========================================================
        self.gmail_cb_vars = {}

        # Bước 1: Login Gmail - Thêm Forwarding mail về @nguyenmaucole.io.vn / @fviainboxes.com / admin@nguyenmaucole.io.vn
        self.gmail_cb_vars[1] = tk.BooleanVar(value=True)
        self.gmail_forwarding_domain_var = tk.StringVar(value="nguyenmaucole.io.vn")
        gm_step1_frame = ttk.Frame(tab_gmail)
        gm_step1_frame.pack(fill=tk.X, anchor=tk.W, pady=3)
        ttk.Checkbutton(
            gm_step1_frame,
            text="1. Login Gmail - Thêm Forwarding mail về:",
            variable=self.gmail_cb_vars[1],
        ).pack(side=tk.LEFT)
        ttk.Radiobutton(
            gm_step1_frame,
            text="@nguyenmaucole.io.vn",
            variable=self.gmail_forwarding_domain_var,
            value="nguyenmaucole.io.vn",
        ).pack(side=tk.LEFT, padx=(8, 4))
        ttk.Radiobutton(
            gm_step1_frame,
            text="@fviainboxes.com",
            variable=self.gmail_forwarding_domain_var,
            value="fviainboxes.com",
        ).pack(side=tk.LEFT, padx=4)
        ttk.Radiobutton(
            gm_step1_frame,
            text="admin@nguyenmaucole.io.vn",
            variable=self.gmail_forwarding_domain_var,
            value="admin@nguyenmaucole.io.vn",
        ).pack(side=tk.LEFT, padx=4)
        # Bỏ tick: không cài forwarding, các bước sau đọc OTP/link ngay trong Gmail của tài khoản
        self.gmail_no_proxy_var = tk.BooleanVar(value=bool(getattr(config, 'GMAIL_STEP1_NO_PROXY', False)))
        self.gmail_manual_login_var = tk.BooleanVar(value=bool(getattr(config, 'GMAIL_MANUAL_LOGIN', False)))
        gm_step1_sub = ttk.Frame(tab_gmail)
        gm_step1_sub.pack(fill=tk.X, anchor=tk.W, pady=(0, 2))
        ttk.Checkbutton(
            gm_step1_sub,
            text="FWMail (bỏ tick = đọc OTP/link trực tiếp từ Gmail)",
            variable=self.fwd_mail_var,
        ).pack(side=tk.LEFT, padx=(24, 4))
        ttk.Checkbutton(
            gm_step1_sub,
            text="Không fake proxy (chỉ bước 1)",
            variable=self.gmail_no_proxy_var,
            command=self._on_gmail_no_proxy_change,
        ).pack(side=tk.LEFT, padx=(12, 4))
        ttk.Checkbutton(
            gm_step1_sub,
            text="Đăng nhập thủ công (không CDP)",
            variable=self.gmail_manual_login_var,
            command=self._on_gmail_manual_login_change,
        ).pack(side=tk.LEFT, padx=(12, 4))

        # Bước 2: Login Shopee bằng Gmail với các thị trường PH, MY, ID, VN
        self.gmail_cb_vars[2] = tk.BooleanVar(value=True)
        self.gmail_shopee_region_var = tk.StringVar(value="Shopee.PH")
        gm_step2_frame = ttk.Frame(tab_gmail)
        gm_step2_frame.pack(fill=tk.X, anchor=tk.W, pady=3)
        ttk.Checkbutton(
            gm_step2_frame,
            text="2. Login Shopee bằng Gmail:",
            variable=self.gmail_cb_vars[2],
        ).pack(side=tk.LEFT)
        ttk.Radiobutton(
            gm_step2_frame,
            text="Shopee.PH",
            variable=self.gmail_shopee_region_var,
            value="Shopee.PH",
        ).pack(side=tk.LEFT, padx=(12, 6))
        ttk.Radiobutton(
            gm_step2_frame,
            text="Shopee MY",
            variable=self.gmail_shopee_region_var,
            value="Shopee MY",
        ).pack(side=tk.LEFT, padx=6)
        ttk.Radiobutton(
            gm_step2_frame,
            text="Shopee ID",
            variable=self.gmail_shopee_region_var,
            value="Shopee ID",
        ).pack(side=tk.LEFT, padx=6)
        ttk.Radiobutton(
            gm_step2_frame,
            text="Shopee VN",
            variable=self.gmail_shopee_region_var,
            value="Shopee VN",
        ).pack(side=tk.LEFT, padx=6)
        ttk.Radiobutton(
            gm_step2_frame,
            text="Shopee TH",
            variable=self.gmail_shopee_region_var,
            value="Shopee TH",
        ).pack(side=tk.LEFT, padx=6)

        # Bước 3: Reg AFF Shopee thị trường tương ứng với bước 2 đã chọn
        self.gmail_cb_vars[3] = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            tab_gmail,
            text="3. Reg AFF Shopee theo thị trường chọn ở bước 2",
            variable=self.gmail_cb_vars[3],
        ).pack(fill=tk.X, anchor=tk.W, pady=3)

        # Bước 4: Change Pass Shopee + Bước 5: Check captcha trắng
        self.gmail_cb_vars[4] = tk.BooleanVar(value=True)
        self.gmail_cb_vars[5] = tk.BooleanVar(value=False)
        gm_step45_frame = ttk.Frame(tab_gmail)
        gm_step45_frame.pack(fill=tk.X, anchor=tk.W, pady=3)
        ttk.Checkbutton(
            gm_step45_frame,
            text="4. Change Pass Shopee (Đổi Pass Shopee)",
            variable=self.gmail_cb_vars[4],
        ).pack(side=tk.LEFT)
        ttk.Checkbutton(
            gm_step45_frame,
            text="5. Check captcha trắng (ghi cột C)",
            variable=self.gmail_cb_vars[5],
        ).pack(side=tk.LEFT, padx=(24, 0))

        # Pass mới Shopee trong Tab Reg Gmail
        gm_pass_frame = ttk.Frame(tab_gmail)
        gm_pass_frame.pack(fill=tk.X, anchor=tk.W, pady=(8, 2))
        ttk.Label(gm_pass_frame, text="Pass mới Shopee:").pack(side=tk.LEFT)
        self.entry_gmail_shopee_pass = ttk.Entry(gm_pass_frame, width=20)
        self.entry_gmail_shopee_pass.insert(0, getattr(config, 'NEW_SHOPEE_PASSWORD', 'Khoa01@c'))
        self.entry_gmail_shopee_pass.pack(side=tk.LEFT, padx=(8, 0))

        # HupSMS API thuê SIM VN trong Tab Reg Gmail
        gm_sms_frame = ttk.Frame(tab_gmail)
        gm_sms_frame.pack(fill=tk.X, anchor=tk.W, pady=(6, 2))
        self.hupsms_enabled_var = tk.BooleanVar(value=bool(getattr(config, 'HUPSMS_ENABLED', False)))
        ttk.Checkbutton(
            gm_sms_frame,
            text="Dùng HupSMS",
            variable=self.hupsms_enabled_var,
            command=self._update_hupsms_state,
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(gm_sms_frame, text="API Key:").pack(side=tk.LEFT)
        self.entry_hupsms_api_key = ttk.Entry(gm_sms_frame, width=28)
        self.entry_hupsms_api_key.insert(0, getattr(config, 'HUPSMS_API_KEY', ''))
        self.entry_hupsms_api_key.pack(side=tk.LEFT, padx=(6, 10))
        ttk.Label(gm_sms_frame, text="Service ID (0=Auto):").pack(side=tk.LEFT)
        self.entry_hupsms_service_id = ttk.Entry(gm_sms_frame, width=7)
        self.entry_hupsms_service_id.insert(0, str(getattr(config, 'HUPSMS_SERVICE_ID', 0) or 0))
        self.entry_hupsms_service_id.pack(side=tk.LEFT, padx=(6, 0))
        self._update_hupsms_state()

        # ==========================================================
        # TAB 3: REG FONE (Thuê SĐT otpgmail.net theo thị trường Shopee)
        #   B1: Reg Shopee theo thị trường (PH / MY / ID / VN)
        #   B2: Reg AFF Shopee theo thị trường bước 1
        #   B3: Thêm Email cho tài khoản Shopee
        #   B4: Đổi Pass Shopee
        # ==========================================================
        self.fone_cb_vars = {}

        # B1: Reg Shopee theo thị trường (thuê SĐT từ otpgmail.net)
        self.fone_cb_vars[1] = tk.BooleanVar(value=True)
        self.fone_shopee_region_var = tk.StringVar(value="Shopee.PH")
        fn_step1_frame = ttk.Frame(tab_fone)
        fn_step1_frame.pack(fill=tk.X, anchor=tk.W, pady=3)
        ttk.Checkbutton(
            fn_step1_frame,
            text="1. Reg Shopee theo thị trường:",
            variable=self.fone_cb_vars[1],
        ).pack(side=tk.LEFT)
        for region_label in ("Shopee.PH", "Shopee MY", "Shopee ID", "Shopee VN", "Shopee TH"):
            ttk.Radiobutton(
                fn_step1_frame,
                text=region_label,
                variable=self.fone_shopee_region_var,
                value=region_label,
            ).pack(side=tk.LEFT, padx=(10 if region_label == "Shopee.PH" else 6, 6))

        # B2: Reg AFF Shopee theo thị trường bước 1
        self.fone_cb_vars[2] = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            tab_fone,
            text="2. Reg AFF Shopee theo thị trường bước 1",
            variable=self.fone_cb_vars[2],
        ).pack(fill=tk.X, anchor=tk.W, pady=3)

        # B3: Thêm Email cho tài khoản Shopee
        self.fone_cb_vars[3] = tk.BooleanVar(value=True)
        self.fone_email_domain_var = tk.StringVar(value="nguyenmaucole.io.vn")
        fn_step3_frame = ttk.Frame(tab_fone)
        fn_step3_frame.pack(fill=tk.X, anchor=tk.W, pady=3)
        ttk.Checkbutton(
            fn_step3_frame,
            text="3. Thêm Email cho tài khoản Shopee:",
            variable=self.fone_cb_vars[3],
        ).pack(side=tk.LEFT)
        ttk.Radiobutton(
            fn_step3_frame,
            text="@nguyenmaucole.io.vn",
            variable=self.fone_email_domain_var,
            value="nguyenmaucole.io.vn",
        ).pack(side=tk.LEFT, padx=(10, 6))
        ttk.Radiobutton(
            fn_step3_frame,
            text="@fviainboxes.com",
            variable=self.fone_email_domain_var,
            value="fviainboxes.com",
        ).pack(side=tk.LEFT, padx=6)

        # B4: Đổi Pass Shopee + Pass mới Shopee
        self.fone_cb_vars[4] = tk.BooleanVar(value=True)
        fn_step4_frame = ttk.Frame(tab_fone)
        fn_step4_frame.pack(fill=tk.X, anchor=tk.W, pady=3)
        ttk.Checkbutton(
            fn_step4_frame,
            text="4. Đổi Pass Shopee",
            variable=self.fone_cb_vars[4],
        ).pack(side=tk.LEFT)
        ttk.Label(fn_step4_frame, text="Pass mới Shopee:").pack(side=tk.LEFT, padx=(24, 6))
        self.entry_fone_shopee_pass = ttk.Entry(fn_step4_frame, width=20)
        self.entry_fone_shopee_pass.insert(0, getattr(config, 'NEW_SHOPEE_PASSWORD', 'Khoa01@c'))
        self.entry_fone_shopee_pass.pack(side=tk.LEFT)

        # Cài đặt API Key https://otpgmail.net/ để thuê SĐT theo thị trường bước 1
        fn_api_frame = ttk.Frame(tab_fone)
        fn_api_frame.pack(fill=tk.X, anchor=tk.W, pady=(8, 2))
        ttk.Label(fn_api_frame, text="OTPGmail API Key (otpgmail.net):").pack(side=tk.LEFT)
        self.entry_otpgmail_api_key = ttk.Entry(fn_api_frame, width=30)
        self.entry_otpgmail_api_key.insert(0, getattr(config, 'OTPGMAIL_API_KEY', ''))
        self.entry_otpgmail_api_key.pack(side=tk.LEFT, padx=(6, 10))
        ttk.Label(fn_api_frame, text="Giá max (VND, 0=Auto):").pack(side=tk.LEFT)
        self.entry_otpgmail_max_price = ttk.Entry(fn_api_frame, width=7)
        self.entry_otpgmail_max_price.insert(0, str(getattr(config, 'OTPGMAIL_MAX_PRICE_VND', 0) or 0))
        self.entry_otpgmail_max_price.pack(side=tk.LEFT, padx=(4, 8))
        ttk.Label(fn_api_frame, text="Service:").pack(side=tk.LEFT)
        self.entry_otpgmail_service = ttk.Entry(fn_api_frame, width=6)
        self.entry_otpgmail_service.insert(0, getattr(config, 'OTPGMAIL_SHOPEE_SERVICE', ''))
        self.entry_otpgmail_service.pack(side=tk.LEFT, padx=(4, 8))
        self.btn_check_otpgmail = ttk.Button(
            fn_api_frame,
            text="Check số dư",
            command=self._check_otpgmail_balance,
        )
        self.btn_check_otpgmail.pack(side=tk.LEFT)

        # ==========================================================
        # GIẢI CAPTCHA (dùng chung cả 3 tab)
        # ==========================================================
        cap_frame = ttk.LabelFrame(main_frame, text="Giải captcha", padding=(6, 4))
        cap_frame.grid(row=7, column=0, columnspan=3, sticky=tk.EW, pady=(8, 0))

        cap_row1 = ttk.Frame(cap_frame)
        cap_row1.pack(fill=tk.X, anchor=tk.W)

        self.captcha_auto_var = tk.BooleanVar(value=bool(getattr(config, "SHOPEE_CAPTCHA_AUTO", True)))
        ttk.Checkbutton(cap_row1, text="Tự động giải", variable=self.captcha_auto_var).pack(side=tk.LEFT)

        ttk.Label(cap_row1, text="   Nguồn:").pack(side=tk.LEFT)
        self.captcha_provider_var = tk.StringVar(value=getattr(config, "CAPTCHA_PROVIDER", "auto"))
        for label, value in (("Local (CaptchaPro → Numpy)", "local"), ("OmoCaptcha API", "omocaptcha")):
            ttk.Radiobutton(
                cap_row1, text=label, value=value, variable=self.captcha_provider_var
            ).pack(side=tk.LEFT, padx=(6, 0))

        self.captcha_fallback_var = tk.BooleanVar(value=bool(getattr(config, "CAPTCHA_FALLBACK_MANUAL", True)))
        ttk.Checkbutton(
            cap_row1, text="  Chờ giải tay khi thua", variable=self.captcha_fallback_var
        ).pack(side=tk.LEFT, padx=(10, 0))

        cap_row2 = ttk.Frame(cap_frame)
        cap_row2.pack(fill=tk.X, anchor=tk.W, pady=(4, 0))
        ttk.Label(cap_row2, text="OmoCaptcha Key:").pack(side=tk.LEFT)
        self.entry_omo_key = ttk.Entry(cap_row2, width=34)
        self.entry_omo_key.insert(0, getattr(config, "OMOCAPTCHA_API_KEY", ""))
        self.entry_omo_key.pack(side=tk.LEFT, padx=(6, 12))

        ttk.Label(cap_row2, text="Ngưỡng:").pack(side=tk.LEFT)
        self.entry_captcha_confidence = ttk.Entry(cap_row2, width=6)
        self.entry_captcha_confidence.insert(0, str(getattr(config, "SHOPEE_LOCAL_MIN_CONFIDENCE", 2.5)))
        self.entry_captcha_confidence.pack(side=tk.LEFT, padx=(4, 12))

        ttk.Label(cap_row2, text="Lượt kéo:").pack(side=tk.LEFT)
        self.entry_captcha_attempts = ttk.Entry(cap_row2, width=4)
        self.entry_captcha_attempts.insert(0, str(getattr(config, "SHOPEE_SOLVE_ATTEMPTS", 2)))
        self.entry_captcha_attempts.pack(side=tk.LEFT, padx=(4, 0))

        row_idx = 8

        # Buttons
        btn_frame = ttk.Frame(main_frame)
        btn_frame.grid(row=row_idx, column=0, columnspan=3, pady=8)
        
        self.btn_start = ttk.Button(btn_frame, text="BẮT ĐẦU", command=self.start_processing)
        self.btn_start.pack(side=tk.LEFT, padx=5)
        
        self.btn_stop = ttk.Button(btn_frame, text="DỪNG (hết dòng)", command=self.stop_processing, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=5)
        row_idx += 1
        
        # Progress Bar
        self.progress_var = tk.DoubleVar()
        self.progress_bar = ttk.Progressbar(main_frame, variable=self.progress_var, maximum=100)
        self.progress_bar.grid(row=row_idx, column=0, columnspan=3, sticky=tk.EW, pady=5)
        row_idx += 1
        
        self.lbl_progress = ttk.Label(main_frame, text="Tiến độ: 0/0 profiles (0%)")
        self.lbl_progress.grid(row=row_idx, column=0, columnspan=3, pady=2)
        row_idx += 1
        
        # Log Area
        self.log_area = scrolledtext.ScrolledText(main_frame, height=15, state='disabled')
        self.log_area.grid(row=row_idx, column=0, columnspan=3, sticky=tk.NSEW, pady=5)
        
        main_frame.rowconfigure(row_idx, weight=1)
        main_frame.columnconfigure(1, weight=1)

    def _load_settings(self):
        """Load settings từ file JSON (nếu có)."""
        if not os.path.exists(SETTINGS_FILE):
            return
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                settings = json.load(f)

            # Điền lại các ô nhập liệu
            for entry, key in [
                (self.entry_sheet_url, "sheet_url"),
                (self.entry_sheet_name, "sheet_name"),
                (self.entry_start_row, "start_row"),
                (self.entry_end_row, "end_row"),
                (self.entry_threads, "max_threads"),
                (self.entry_sa, "sa_file"),
                (self.entry_hotmail_pass, "hotmail_pass"),
                (self.entry_shopee_pass, "shopee_pass"),
                (self.entry_gmail_shopee_pass, "gmail_shopee_pass"),
                (self.entry_fone_shopee_pass, "fone_shopee_pass"),
                (self.entry_hupsms_api_key, "hupsms_api_key"),
                (self.entry_hupsms_service_id, "hupsms_service_id"),
                (self.entry_otpgmail_api_key, "otpgmail_api_key"),
                (self.entry_otpgmail_max_price, "otpgmail_max_price_vnd"),
                (self.entry_otpgmail_service, "otpgmail_service"),
                (self.entry_omo_key, "omocaptcha_api_key"),
                (self.entry_captcha_confidence, "captcha_confidence"),
                (self.entry_captcha_attempts, "captcha_attempts"),
            ]:
                if key in settings and (
                    (
                        key != "hupsms_api_key"
                        or str(settings[key]).strip()
                        or not getattr(config, "HUPSMS_API_KEY", "")
                    )
                    and (
                        key != "otpgmail_api_key"
                        or str(settings[key]).strip()
                        or not getattr(config, "OTPGMAIL_API_KEY", "")
                    )
                    and (
                        key != "omocaptcha_api_key"
                        or str(settings[key]).strip()
                        or not getattr(config, "OMOCAPTCHA_API_KEY", "")
                    )
                ):
                    prev_state = str(entry.cget("state"))
                    if prev_state == "disabled":
                        entry.configure(state="normal")
                    entry.delete(0, tk.END)
                    entry.insert(0, str(settings[key]))
                    if prev_state == "disabled":
                        entry.configure(state="disabled")


            # Trình duyệt quản lý profile (mặc định aptmbrowser nếu chưa lưu)
            bp = str(settings.get("browser_provider") or "").strip().lower()
            if bp == "shardbrowser":
                bp = "aptmbrowser"
            if bp in ("aptmbrowser", "gemlogin"):
                self.browser_provider_var.set(bp)
            if "fast_white_captcha_headless" in settings:
                self.fast_white_captcha_var.set(bool(settings.get("fast_white_captcha_headless")))
            self._update_browser_hint()

            # Cấu hình giải captcha
            if "captcha_auto" in settings:
                self.captcha_auto_var.set(bool(settings.get("captcha_auto")))
            if "captcha_fallback" in settings:
                self.captcha_fallback_var.set(bool(settings.get("captcha_fallback")))
            provider = settings.get("captcha_provider")
            if provider in ("local", "omocaptcha"):
                self.captcha_provider_var.set(provider)

            # Nút tích FWMail, Không fake proxy, Đăng nhập thủ công & Dùng HupSMS (tab Reg Gmail): nhớ lựa chọn lần trước
            if "fwd_mail" in settings:
                self.fwd_mail_var.set(bool(settings.get("fwd_mail")))
            if "gmail_no_proxy" in settings:
                self.gmail_no_proxy_var.set(bool(settings.get("gmail_no_proxy")))
            if "gmail_manual_login" in settings:
                self.gmail_manual_login_var.set(bool(settings.get("gmail_manual_login")))
            if "hupsms_enabled" in settings:
                self.hupsms_enabled_var.set(bool(settings.get("hupsms_enabled")))
            self._update_hupsms_state()

            # Tab đang chọn (0: Reg Clone, 1: Reg Gmail, 2: Reg Fone)
            active_tab = settings.get("active_tab", 0)
            if active_tab in (0, 1, 2):
                self.notebook.select(active_tab)

            # Checkboxes Tab Reg Clone (1 -> 6)
            if settings.get("cb_fb"):
                self.cb_vars[1].set(True)
            if settings.get("cb_fb_no_cookie"):
                self.fb_no_cookie_var.set(True)
            if "cb_fb_skip_captcha" in settings:
                self.fb_skip_captcha_var.set(bool(settings.get("cb_fb_skip_captcha")))
            if "cb_shopee_login" in settings:
                self.cb_vars[2].set(bool(settings.get("cb_shopee_login")))
            if settings.get("cb_hotmail"):
                self.cb_vars[3].set(True)
            if "cb_hotmail_change_pass" in settings:
                self.hotmail_change_pass_var.set(bool(settings.get("cb_hotmail_change_pass")))
            if settings.get("cb_hotmail_change_recovery"):
                self.hotmail_change_recovery_var.set(True)
            rec_dom = settings.get("hotmail_recovery_domain")
            if rec_dom in ("nguyenmaucole.io.vn", "fviainboxes.com"):
                self.hotmail_recovery_domain_var.set(rec_dom)
            if settings.get("cb_forwarding"):
                self.cb_vars[4].set(True)
            fwd_dom = settings.get("hotmail_forwarding_domain")
            if fwd_dom in ("nguyenmaucole.io.vn", "fviainboxes.com", "admin@nguyenmaucole.io.vn"):
                self.hotmail_forwarding_domain_var.set(fwd_dom)
            if "cb_shopee_aff" in settings:
                self.cb_vars[5].set(bool(settings.get("cb_shopee_aff")))
            if settings.get("cb_shopee_pass"):
                self.cb_vars[6].set(True)
            if "cb_check_white_captcha" in settings:
                self.cb_vars[7].set(bool(settings.get("cb_check_white_captcha")))

            # Thị trường Shopee Tab Reg Clone
            market = settings.get("shopee_market")
            if market in ("Shopee.PH", "Shopee MY", "Shopee ID", "Shopee VN", "Shopee TH"):
                self.shopee_region_var.set(market)
            else:
                old_val = settings.get("shopee_region", 0)
                old_map = {3: "Shopee.PH", 4: "Shopee.PH", 5: "Shopee MY", 6: "Shopee ID"}
                if old_val in old_map:
                    self.shopee_region_var.set(old_map[old_val])
                    if "cb_shopee_login" not in settings:
                        self.cb_vars[2].set(True)
                    if "cb_shopee_aff" not in settings:
                        self.cb_vars[5].set(True)

            # Checkboxes & Radio Tab Reg Gmail (1 -> 5)
            for s in (1, 2, 3, 4, 5):
                k = f"gmail_cb_{s}"
                if k in settings:
                    self.gmail_cb_vars[s].set(bool(settings.get(k)))
            gm_fwd_dom = settings.get("gmail_forwarding_domain")
            if gm_fwd_dom in ("nguyenmaucole.io.vn", "fviainboxes.com", "admin@nguyenmaucole.io.vn"):
                self.gmail_forwarding_domain_var.set(gm_fwd_dom)
            gm_market = settings.get("gmail_shopee_market")
            if gm_market in ("Shopee.PH", "Shopee MY", "Shopee ID", "Shopee VN", "Shopee TH"):
                self.gmail_shopee_region_var.set(gm_market)

            # Checkboxes & Radio Tab Reg Fone (1 -> 4)
            for s in (1, 2, 3, 4):
                k = f"fone_cb_{s}"
                if k in settings:
                    self.fone_cb_vars[s].set(bool(settings.get(k)))
            fn_market = settings.get("fone_shopee_market")
            if fn_market in ("Shopee.PH", "Shopee MY", "Shopee ID", "Shopee VN", "Shopee TH"):
                self.fone_shopee_region_var.set(fn_market)
            fn_dom = settings.get("fone_email_domain")
            if fn_dom in ("nguyenmaucole.io.vn", "fviainboxes.com"):
                self.fone_email_domain_var.set(fn_dom)

        except Exception:
            pass  # File lỗi thì bỏ qua, dùng default

    def _save_settings(self):
        """Lưu settings hiện tại ra file JSON."""
        try:
            active_tab = self.notebook.index(self.notebook.select())
        except Exception:
            active_tab = 0

        settings = {
            "active_tab": active_tab,
            "browser_provider": self.browser_provider_var.get(),
            "fast_white_captcha_headless": bool(self.fast_white_captcha_var.get()),
            "sheet_url": self.entry_sheet_url.get(),
            "sheet_name": self.entry_sheet_name.get(),
            "start_row": self.entry_start_row.get(),
            "end_row": self.entry_end_row.get(),
            "max_threads": self.entry_threads.get(),
            "sa_file": self.entry_sa.get(),
            "hotmail_pass": self.entry_hotmail_pass.get(),
            "shopee_pass": self.entry_shopee_pass.get(),
            "gmail_shopee_pass": self.entry_gmail_shopee_pass.get(),
            "fone_shopee_pass": self.entry_fone_shopee_pass.get(),
            "cb_fb": self.cb_vars[1].get(),
            "cb_fb_no_cookie": self.fb_no_cookie_var.get(),
            "cb_fb_skip_captcha": self.fb_skip_captcha_var.get(),
            "cb_shopee_login": self.cb_vars[2].get(),
            "shopee_market": self.shopee_region_var.get(),
            "cb_hotmail": self.cb_vars[3].get(),
            "cb_hotmail_change_pass": self.hotmail_change_pass_var.get(),
            "cb_hotmail_change_recovery": self.hotmail_change_recovery_var.get(),
            "hotmail_recovery_domain": self.hotmail_recovery_domain_var.get(),
            "cb_forwarding": self.cb_vars[4].get(),
            "hotmail_forwarding_domain": self.hotmail_forwarding_domain_var.get(),
            "cb_shopee_aff": self.cb_vars[5].get(),
            "cb_shopee_pass": self.cb_vars[6].get(),
            "cb_check_white_captcha": self.cb_vars[7].get(),
            "gmail_cb_1": self.gmail_cb_vars[1].get(),
            "gmail_cb_2": self.gmail_cb_vars[2].get(),
            "gmail_cb_3": self.gmail_cb_vars[3].get(),
            "gmail_cb_4": self.gmail_cb_vars[4].get(),
            "gmail_cb_5": self.gmail_cb_vars[5].get(),
            "gmail_forwarding_domain": self.gmail_forwarding_domain_var.get(),
            "fwd_mail": bool(self.fwd_mail_var.get()),
            "gmail_no_proxy": bool(self.gmail_no_proxy_var.get()),
            "gmail_manual_login": bool(self.gmail_manual_login_var.get()),
            "gmail_shopee_market": self.gmail_shopee_region_var.get(),
            "hupsms_enabled": bool(self.hupsms_enabled_var.get()),
            "hupsms_api_key": self.entry_hupsms_api_key.get().strip(),
            "hupsms_service_id": self.entry_hupsms_service_id.get().strip(),
            "fone_cb_1": self.fone_cb_vars[1].get(),
            "fone_cb_2": self.fone_cb_vars[2].get(),
            "fone_cb_3": self.fone_cb_vars[3].get(),
            "fone_cb_4": self.fone_cb_vars[4].get(),
            "fone_shopee_market": self.fone_shopee_region_var.get(),
            "fone_email_domain": self.fone_email_domain_var.get(),
            "otpgmail_api_key": self.entry_otpgmail_api_key.get().strip(),
            "otpgmail_max_price_vnd": self.entry_otpgmail_max_price.get().strip(),
            "otpgmail_service": self.entry_otpgmail_service.get().strip(),
            "captcha_auto": bool(self.captcha_auto_var.get()),
            "captcha_fallback": bool(self.captcha_fallback_var.get()),
            "captcha_provider": self.captcha_provider_var.get(),
            "omocaptcha_api_key": self.entry_omo_key.get().strip(),
            "captcha_confidence": self.entry_captcha_confidence.get().strip(),
            "captcha_attempts": self.entry_captcha_attempts.get().strip(),
        }
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(settings, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _on_close(self):
        """Lưu settings, đóng các trình duyệt automation đang mở (nếu có) rồi thoát tiến trình."""
        self.stop_flag.set()
        self._save_settings()
        callback = getattr(self, "force_stop_callback", None)
        if callback and self.processing_thread is not None and self.processing_thread.is_alive():
            try:
                callback("đóng cửa sổ phần mềm")
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)

    def _update_hupsms_state(self):
        try:
            st = "normal" if self.hupsms_enabled_var.get() else "disabled"
            self.entry_hupsms_api_key.configure(state=st)
            self.entry_hupsms_service_id.configure(state=st)
        except Exception:
            pass

    def _update_browser_hint(self):
        try:
            bp = (self.browser_provider_var.get() or "aptmbrowser").strip().lower()
            if bp == "gemlogin":
                port = getattr(config, "GEMLOGIN_API_PORT", 1010)
                self.lbl_browser_hint.config(text=f"(API 127.0.0.1:{port})")
                if hasattr(self, "chk_fast_white_captcha"):
                    self.chk_fast_white_captcha.config(state=tk.DISABLED)
            else:
                port = getattr(config, "APTMBROWSER_API_PORT", getattr(config, "SHARDBROWSER_API_PORT", 40325))
                sdir = getattr(config, "APTMBROWSER_DIR", getattr(config, "SHARDBROWSER_DIR", r"E:\1 -APTMBrowser"))
                self.lbl_browser_hint.config(text=f"(API 127.0.0.1:{port} • {sdir})")
                if hasattr(self, "chk_fast_white_captcha"):
                    self.chk_fast_white_captcha.config(state=tk.NORMAL)
        except Exception:
            pass

    def _browse_sa(self):
        filepath = filedialog.askopenfilename(filetypes=[("JSON files", "*.json"), ("All files", "*.*")])
        if filepath:
            self.entry_sa.delete(0, tk.END)
            self.entry_sa.insert(0, filepath)
            
    def _on_fb_no_cookie_change(self):
        if self.fb_no_cookie_var.get() and not self.cb_vars[1].get():
            self.cb_vars[1].set(True)

    def _on_fb_skip_captcha_change(self):
        if self.fb_skip_captcha_var.get() and not self.cb_vars[1].get():
            self.cb_vars[1].set(True)

    def _on_gmail_no_proxy_change(self):
        if self.gmail_no_proxy_var.get() and not self.gmail_cb_vars[1].get():
            self.gmail_cb_vars[1].set(True)

    def _on_gmail_manual_login_change(self):
        if self.gmail_manual_login_var.get() and not self.gmail_cb_vars[1].get():
            self.gmail_cb_vars[1].set(True)

    def prompt_manual_gmail_login(
        self,
        row_index: int,
        profile_name: str,
        gmail_email: str,
        gmail_password: str,
        recovery_email: str = "",
        twofa_secret: str = "",
        browser_pid=None,
        stop_flag=None,
    ) -> str:
        """
        Hiển thị bảng hỗ trợ gọn (always-on-top) để người dùng đăng nhập Gmail thủ công trên
        trình duyệt chế độ thường (không CDP):
          - Tự copy Email sẵn vào clipboard khi mở.
          - Tự xoay vòng Clipboard theo thứ tự: Email -> Mật khẩu -> Mã 2FA -> Mail khôi phục
            sau mỗi lần bạn bấm Ctrl+V (hoặc khi bấm nút 'Copy tiếp').
          - Nút Copy nhanh riêng từng mục + tự cập nhật mã 2FA từng giây.
          - Tự nhận biết khi người dùng đóng cửa sổ trình duyệt hoặc bấm 'Đã đăng nhập xong'.
        Trả về: 'done' | 'skip' | 'stop'.
        """
        result = {"action": "done"}
        done_event = threading.Event()

        def _open_dialog():
            import ctypes
            import time as _time

            if stop_flag is not None and stop_flag.is_set():
                result["action"] = "stop"
                done_event.set()
                return

            dlg = tk.Toplevel(self.root)
            dlg.withdraw()
            dlg.title(f"Đăng nhập Gmail thủ công - Dòng {row_index} ({profile_name})")
            dlg.attributes("-topmost", True)
            dlg.resizable(False, False)

            frm = ttk.Frame(dlg, padding="12")
            frm.pack(fill=tk.BOTH, expand=True)

            ttk.Label(
                frm,
                text=f"Dòng {row_index}  |  Profile: {profile_name}",
                font=("Segoe UI", 10, "bold"),
            ).grid(row=0, column=0, columnspan=3, sticky=tk.W, pady=(0, 4))

            ttk.Label(
                frm,
                text=(
                    "Trình duyệt đang mở ở chế độ THƯỜNG (không CDP). "
                    "Bấm Ctrl+V từng bước (Email → Mật khẩu → 2FA), xong bấm 'Đã xong' hoặc đóng trình duyệt."
                ),
                foreground="#444444",
                wraplength=480,
            ).grid(row=1, column=0, columnspan=3, sticky=tk.W, pady=(0, 8))

            status_var = tk.StringVar(value="Đang chuẩn bị Clipboard...")
            auto_rotate_var = tk.BooleanVar(value=True)

            clean_2fa = (twofa_secret or "").strip()
            clean_rec = (recovery_email or "").strip()
            totp_var = tk.StringVar(value="------") if clean_2fa else None
            totp_timer_lbl = None

            def _get_live_2fa() -> str:
                if not clean_2fa:
                    return ""
                try:
                    from modules.totp_generator import generate_2fa_code
                    code = generate_2fa_code(clean_2fa)
                    if totp_var is not None:
                        totp_var.set(code)
                    return code
                except Exception:
                    return totp_var.get() if totp_var is not None else ""

            # Hàng đợi xoay vòng Clipboard: Email -> Mật khẩu -> Mã 2FA -> Mail khôi phục
            clip_queue = []
            if gmail_email:
                clip_queue.append(("Email", lambda: gmail_email))
            if gmail_password:
                clip_queue.append(("Mật khẩu", lambda: gmail_password))
            if clean_2fa:
                clip_queue.append(("Mã 2FA", _get_live_2fa))
            if clean_rec:
                clip_queue.append(("Mail khôi phục", lambda: clean_rec))

            queue_state = {
                "idx": 0,
                "finished_all": False,
                "last_advance_ts": _time.monotonic(),
            }
            btn_next_clip = None

            def _update_next_button_label():
                if btn_next_clip is None or not clip_queue:
                    return
                nxt = queue_state["idx"] + 1
                if not queue_state["finished_all"] and nxt < len(clip_queue):
                    btn_next_clip.config(text=f"⏭ Copy tiếp: {clip_queue[nxt][0]}")
                else:
                    btn_next_clip.config(text=f"🔄 Nạp lại: {clip_queue[0][0]}")

            def _set_clipboard(val: str) -> bool:
                try:
                    dlg.clipboard_clear()
                    dlg.clipboard_append(val)
                    dlg.update_idletasks()
                    return True
                except Exception:
                    return False

            def _load_queue_index(idx: int, prefix_msg: str = ""):
                if not clip_queue:
                    return
                idx = max(0, min(idx, len(clip_queue) - 1))
                label, getter = clip_queue[idx]
                val = getter()
                queue_state["idx"] = idx
                queue_state["finished_all"] = False
                if _set_clipboard(val):
                    nxt_hint = (
                        f" (dán xong tự chuyển sang {clip_queue[idx + 1][0]})"
                        if (auto_rotate_var.get() and idx + 1 < len(clip_queue))
                        else ""
                    )
                    status_var.set(f"{prefix_msg}📋 Clipboard đang giữ: [{label}]{nxt_hint}")
                else:
                    status_var.set(f"Không copy được {label}")
                _update_next_button_label()

            def _copy_specific(label: str, getter):
                val = getter()
                # Đồng bộ vị trí hàng đợi theo mục vừa bấm Copy
                for q_i, (q_lb, _) in enumerate(clip_queue):
                    if q_lb == label:
                        queue_state["idx"] = q_i
                        queue_state["finished_all"] = False
                        break
                queue_state["last_advance_ts"] = _time.monotonic()
                if _set_clipboard(val):
                    nxt_i = queue_state["idx"] + 1
                    nxt_hint = (
                        f" (dán xong tự chuyển sang {clip_queue[nxt_i][0]})"
                        if (auto_rotate_var.get() and nxt_i < len(clip_queue))
                        else ""
                    )
                    status_var.set(f"✅ Đã copy [{label}] vào Clipboard{nxt_hint}")
                else:
                    status_var.set(f"Không copy được {label}")
                _update_next_button_label()

            def _step_next_clip():
                if not clip_queue:
                    return
                queue_state["last_advance_ts"] = _time.monotonic()
                nxt = queue_state["idx"] + 1
                if not queue_state["finished_all"] and nxt < len(clip_queue):
                    _load_queue_index(nxt, prefix_msg="✅ Đã chuyển bước → ")
                else:
                    _load_queue_index(0, prefix_msg="🔄 Đã nạp lại → ")

            r_i = 2

            def _add_copy_row(label: str, value: str, btn_text: str):
                nonlocal r_i
                ttk.Label(frm, text=f"{label}:").grid(row=r_i, column=0, sticky=tk.W, pady=2)
                ent = ttk.Entry(frm, width=38)
                ent.insert(0, value)
                ent.configure(state="readonly")
                ent.grid(row=r_i, column=1, sticky=tk.EW, padx=6, pady=2)
                ttk.Button(
                    frm,
                    text=btn_text,
                    width=12,
                    command=lambda v=value, lb=label: _copy_specific(lb, lambda x=v: x),
                ).grid(row=r_i, column=2, pady=2)
                r_i += 1
                return ent

            _add_copy_row("Email", gmail_email, "Copy Email")
            _add_copy_row("Mật khẩu", gmail_password, "Copy Pass")
            if clean_2fa:
                ttk.Label(frm, text="Mã 2FA:").grid(row=r_i, column=0, sticky=tk.W, pady=2)
                totp_box = ttk.Frame(frm)
                totp_box.grid(row=r_i, column=1, sticky=tk.EW, padx=6, pady=2)
                totp_ent = ttk.Entry(totp_box, textvariable=totp_var, width=14, state="readonly")
                totp_ent.pack(side=tk.LEFT)
                totp_timer_lbl = ttk.Label(totp_box, text="", foreground="#666666")
                totp_timer_lbl.pack(side=tk.LEFT, padx=(8, 0))
                ttk.Button(
                    frm,
                    text="Copy 2FA",
                    width=12,
                    command=lambda: _copy_specific("Mã 2FA", _get_live_2fa),
                ).grid(row=r_i, column=2, pady=2)
                r_i += 1
            if clean_rec:
                _add_copy_row("Mail khôi phục", clean_rec, "Copy Mail KP")

            # Thanh điều khiển xoay vòng Clipboard
            clip_ctrl = ttk.Frame(frm)
            clip_ctrl.grid(row=r_i, column=0, columnspan=3, sticky=tk.EW, pady=(6, 2))
            ttk.Checkbutton(
                clip_ctrl,
                text="Tự chuyển Clipboard sau mỗi lần Ctrl+V",
                variable=auto_rotate_var,
                command=_update_next_button_label,
            ).pack(side=tk.LEFT)
            btn_next_clip = ttk.Button(
                clip_ctrl,
                text="⏭ Copy tiếp",
                command=_step_next_clip,
            )
            btn_next_clip.pack(side=tk.RIGHT, padx=(6, 0))
            ttk.Button(
                clip_ctrl,
                text="🔄 Từ đầu",
                width=9,
                command=lambda: _load_queue_index(0, prefix_msg="🔄 Đã nạp lại → "),
            ).pack(side=tk.RIGHT)
            r_i += 1

            ttk.Label(
                frm,
                textvariable=status_var,
                foreground="#0b6623",
                font=("Segoe UI", 9, "bold"),
                wraplength=480,
            ).grid(row=r_i, column=0, columnspan=3, sticky=tk.W, pady=(4, 8))
            r_i += 1

            closed_flag = {"closed": False}

            def _finish(action: str):
                if closed_flag["closed"]:
                    return
                closed_flag["closed"] = True
                result["action"] = action
                try:
                    dlg.destroy()
                except Exception:
                    pass
                done_event.set()

            btn_row = ttk.Frame(frm)
            btn_row.grid(row=r_i, column=0, columnspan=3, pady=(2, 0))
            ttk.Button(
                btn_row,
                text="✅ Đã đăng nhập xong (Tiếp tục)",
                command=lambda: _finish("done"),
            ).pack(side=tk.LEFT, padx=6)
            ttk.Button(
                btn_row,
                text="⏭️ Bỏ qua dòng này",
                command=lambda: _finish("skip"),
            ).pack(side=tk.LEFT, padx=6)

            dlg.protocol("WM_DELETE_WINDOW", lambda: _finish("done"))

            # Đặt hộp thoại hỗ trợ LUÔN ở góc trên-trái Màn hình 1 (cùng màn với trình duyệt login tay)
            try:
                from utils.screens import manual_login_monitor1_layout
                m1 = manual_login_monitor1_layout()
                mon = m1.get("monitor") or {}
                dpos = m1.get("dialog") or {}
                dlg.update_idletasks()
                dw = dlg.winfo_reqwidth() or 500
                dh = dlg.winfo_reqheight() or 240
                mx = int(mon.get("x", 0))
                my = int(mon.get("y", 0))
                mw = int(mon.get("width", 1920))
                mh = int(mon.get("height", 1040))
                dx = max(mx, min(int(dpos.get("x", mx + 16)), mx + max(0, mw - dw)))
                dy = max(my, min(int(dpos.get("y", my + 36)), my + max(0, mh - dh)))
                dlg.geometry(f"+{dx}+{dy}")
            except Exception:
                pass
            try:
                dlg.deiconify()
                dlg.lift()
            except Exception:
                pass

            # Tự copy mục đầu tiên (Email) ngay khi hộp thoại mở
            if clip_queue:
                _load_queue_index(0, prefix_msg="✅ Sẵn sàng → ")

            # Theo dõi tổ hợp Ctrl+V của người dùng (chỉ đọc trạng thái phím, KHÔNG gửi phím vào trình duyệt)
            # Đợi nhả phím V + 300ms để Chrome kịp đọc xong nội dung vừa dán rồi mới nạp mục kế tiếp vào Clipboard.
            VK_CONTROL = 0x11
            VK_V = 0x56
            user32 = ctypes.windll.user32 if os.name == "nt" else None
            paste_watch = {
                "was_down": False,
                "pending_release": False,
                "pressed_at": 0.0,
                "ready_after": _time.monotonic() + 0.6,
            }

            def _advance_after_paste():
                if closed_flag["closed"] or not auto_rotate_var.get() or not clip_queue:
                    return
                prev_idx = queue_state["idx"]
                prev_label = clip_queue[prev_idx][0] if prev_idx < len(clip_queue) else ""
                nxt_idx = prev_idx + 1
                queue_state["last_advance_ts"] = _time.monotonic()
                if nxt_idx < len(clip_queue):
                    _load_queue_index(nxt_idx, prefix_msg=f"Vừa dán {prev_label} → ")
                else:
                    queue_state["finished_all"] = True
                    status_var.set(
                        f"✅ Đã dán xong {prev_label} (hết danh sách). Đăng nhập xong bấm 'Đã xong' hoặc đóng trình duyệt."
                    )
                    _update_next_button_label()

            def _poll_keys():
                if closed_flag["closed"]:
                    return
                if user32 is not None and auto_rotate_var.get() and clip_queue and not queue_state["finished_all"]:
                    now = _time.monotonic()
                    if now >= paste_watch["ready_after"]:
                        ctrl_down = bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
                        v_down = bool(user32.GetAsyncKeyState(VK_V) & 0x8000)
                        combo_down = ctrl_down and v_down
                        if combo_down and not paste_watch["was_down"] and (now - queue_state["last_advance_ts"] >= 0.45):
                            paste_watch["pending_release"] = True
                            paste_watch["pressed_at"] = now
                        elif paste_watch["pending_release"] and (not v_down or (now - paste_watch["pressed_at"]) >= 0.35):
                            paste_watch["pending_release"] = False
                            queue_state["last_advance_ts"] = now
                            # Chờ 300ms sau khi nhả phím để Chrome đọc xong nội dung vừa dán rồi mới đổi Clipboard
                            dlg.after(300, _advance_after_paste)
                        paste_watch["was_down"] = combo_down
                dlg.after(50, _poll_keys)

            dlg.after(100, _poll_keys)

            # Theo dõi PID trình duyệt (nếu người dùng tự đóng trình duyệt -> tự hoàn tất) + cập nhật 2FA
            from modules.gemlogin_manager import is_process_alive

            pid_seen_alive = {"seen": bool(browser_pid and is_process_alive(browser_pid))}

            def _poll():
                if closed_flag["closed"]:
                    return
                if stop_flag is not None and stop_flag.is_set():
                    _finish("stop")
                    return
                if clean_2fa and totp_var is not None:
                    try:
                        from modules.totp_generator import generate_2fa_code, get_remaining_seconds
                        totp_var.set(generate_2fa_code(clean_2fa))
                        if totp_timer_lbl is not None:
                            totp_timer_lbl.config(text=f"({get_remaining_seconds()}s)")
                    except Exception:
                        pass
                if browser_pid:
                    alive = is_process_alive(browser_pid)
                    if alive:
                        pid_seen_alive["seen"] = True
                    elif pid_seen_alive["seen"]:
                        status_var.set("Đã phát hiện đóng trình duyệt -> đang lưu phiên & tiếp tục...")
                        dlg.after(400, lambda: _finish("done"))
                        return
                dlg.after(700, _poll)

            dlg.after(300, _poll)

        try:
            self.root.after(0, _open_dialog)
            done_event.wait()
        except Exception:
            return "stop"
        return result["action"]

    def _check_otpgmail_balance(self):
        """Kiểm tra nhanh số dư VND & giá thuê số Shopee của thị trường đang chọn trên otpgmail.net."""
        api_key = self.entry_otpgmail_api_key.get().strip()
        if not api_key:
            messagebox.showerror("Lỗi", "Vui lòng nhập OTPGmail API Key trước khi kiểm tra số dư.")
            return
        region = self.fone_shopee_region_var.get()
        service_override = self.entry_otpgmail_service.get().strip()
        try:
            self.btn_check_otpgmail.config(state=tk.DISABLED)
        except Exception:
            pass
        self.add_log(f"[OTPGmail] Đang kiểm tra số dư và giá thuê số cho {region}...")

        def _worker_check():
            try:
                from modules.otpgmail_phone_api import OtpGmailPhoneClient, get_country_for_shopee_region
                client = OtpGmailPhoneClient(api_key=api_key)
                bal = client.get_balance()
                svc_code = client.resolve_shopee_service_code(override_code=service_override)
                iso, _ = get_country_for_shopee_region(region)
                offer = client.find_country_offer(svc_code, iso, prefer_real=True)
                if offer:
                    self.add_log(
                        f"[OTPGmail] ✅ Số dư: {bal:,} VND | Dịch vụ Shopee='{svc_code}' | "
                        f"{region} ({iso}): {int(offer.get('priceVnd') or 0):,} VND/số, "
                        f"tồn kho={offer.get('stock', 0)}, rank={offer.get('rank', '?')}"
                    )
                else:
                    self.add_log(
                        f"[OTPGmail] ✅ Số dư: {bal:,} VND | Dịch vụ Shopee='{svc_code}' | "
                        f"Chưa thấy tồn kho cho {region} ({iso})."
                    )
            except Exception as exc:
                self.add_log(f"[OTPGmail] ❌ Lỗi kiểm tra API: {exc}")
            finally:
                try:
                    self.root.after(0, lambda: self.btn_check_otpgmail.config(state=tk.NORMAL))
                except Exception:
                    pass

        threading.Thread(target=_worker_check, daemon=True).start()

    def get_active_mode(self) -> str:
        """Trả về 'fone' nếu ở Tab 'Reg Fone', 'gmail' nếu ở Tab 'Reg Gmail', ngược lại 'clone'."""
        try:
            idx = self.notebook.index(self.notebook.select())
            if idx == 2:
                return "fone"
            if idx == 1:
                return "gmail"
            return "clone"
        except Exception:
            return "clone"

    def get_selected_steps(self):
        mode = self.get_active_mode()
        steps = []
        if mode == "fone":
            for s in (1, 2, 3, 4):
                if self.fone_cb_vars[s].get():
                    steps.append(s)
        elif mode == "gmail":
            for s in (1, 2, 3, 4, 5):
                if self.gmail_cb_vars[s].get():
                    steps.append(s)
        else:
            for s in (1, 2, 3, 4, 5, 6, 7):
                if self.cb_vars[s].get():
                    steps.append(s)
        return steps
        
    def _captcha_config(self):
        """Gói cấu hình giải captcha từ GUI (đọc an toàn, sai kiểu thì dùng mặc định)."""
        try:
            confidence = float(self.entry_captcha_confidence.get().strip() or 2.5)
        except ValueError:
            confidence = 2.5
        try:
            attempts = max(1, int(self.entry_captcha_attempts.get().strip() or 2))
        except ValueError:
            attempts = 2
        return {
            'SHOPEE_CAPTCHA_AUTO': bool(self.captcha_auto_var.get()),
            'CAPTCHA_PROVIDER': self.captcha_provider_var.get(),
            'CAPTCHA_FALLBACK_MANUAL': bool(self.captcha_fallback_var.get()),
            'OMOCAPTCHA_API_KEY': self.entry_omo_key.get().strip(),
            'SHOPEE_LOCAL_MIN_CONFIDENCE': confidence,
            'SHOPEE_SOLVE_ATTEMPTS': attempts,
        }

    def get_config(self):
        # "From Row" nhận cả DANH SÁCH: 268,270,278 hoặc 268 270 278 (dấu phẩy / chấm phẩy / khoảng trắng).
        # Khi có danh sách, phần mềm chạy đúng các dòng đó, bỏ qua ô "To Row".
        raw_input = (self.entry_start_row.get() or "").strip()
        tokens = [p.strip() for p in raw_input.replace(";", ",").replace(" ", ",").split(",") if p.strip()]
        has_list_separator = ("," in raw_input) or (";" in raw_input) or (len(tokens) > 1)
        row_list = [int(p) for p in tokens if p.isdigit()] if has_list_separator else []
        try:
            start_row = row_list[0] if row_list else int(raw_input)
        except ValueError:
            start_row = 2
        try:
            end_row = int(self.entry_end_row.get())
        except ValueError:
            end_row = max(row_list) if row_list else 10
        if row_list:
            end_row = max(end_row, max(row_list))

        try:
            max_threads = max(1, int(self.entry_threads.get()))
        except ValueError:
            max_threads = getattr(config, 'MAX_THREADS', 4)

        mode = self.get_active_mode()
        browser_provider = (self.browser_provider_var.get() or "aptmbrowser").strip().lower()
        if browser_provider == "shardbrowser":
            browser_provider = "aptmbrowser"
        if browser_provider not in ("aptmbrowser", "gemlogin"):
            browser_provider = "aptmbrowser"
        if mode == "fone":
            try:
                max_price_vnd = max(0, int((self.entry_otpgmail_max_price.get() or "0").strip()))
            except ValueError:
                max_price_vnd = 0
            return {
                'MODE': 'fone',
                'BROWSER_PROVIDER': browser_provider,
                'FAST_WHITE_CAPTCHA_HEADLESS': bool(self.fast_white_captcha_var.get()),
                'GOOGLE_SHEET_URL': self.entry_sheet_url.get(),
                'SHEET_NAME': self.entry_sheet_name.get(),
                'START_ROW': start_row,
                'END_ROW': end_row,
                'ROW_LIST': row_list,
                'MAX_THREADS': max_threads,
                'GOOGLE_SERVICE_ACCOUNT_FILE': self.entry_sa.get(),
                'NEW_SHOPEE_PASSWORD': self.entry_fone_shopee_pass.get(),
                'SHOPEE_REGION': self.fone_shopee_region_var.get(),
                'FONE_EMAIL_DOMAIN': self.fone_email_domain_var.get(),
                'OTPGMAIL_API_KEY': self.entry_otpgmail_api_key.get().strip(),
                'OTPGMAIL_MAX_PRICE_VND': max_price_vnd,
                'OTPGMAIL_SHOPEE_SERVICE': self.entry_otpgmail_service.get().strip(),
                **self._captcha_config(),
            }

        if mode == "gmail":
            return {
                'MODE': 'gmail',
                'BROWSER_PROVIDER': browser_provider,
                'FAST_WHITE_CAPTCHA_HEADLESS': bool(self.fast_white_captcha_var.get()),
                'GOOGLE_SHEET_URL': self.entry_sheet_url.get(),
                'SHEET_NAME': self.entry_sheet_name.get(),
                'START_ROW': start_row,
                'END_ROW': end_row,
                'ROW_LIST': row_list,
                'MAX_THREADS': max_threads,
                'GOOGLE_SERVICE_ACCOUNT_FILE': self.entry_sa.get(),
                'NEW_SHOPEE_PASSWORD': self.entry_gmail_shopee_pass.get(),
                'SHOPEE_REGION': self.gmail_shopee_region_var.get(),
                'GMAIL_FORWARDING_DOMAIN': self.gmail_forwarding_domain_var.get(),
                'GMAIL_FORWARDING_ENABLED': bool(self.fwd_mail_var.get()),
                'GMAIL_STEP1_NO_PROXY': bool(self.gmail_no_proxy_var.get()),
                'GMAIL_MANUAL_LOGIN': bool(self.gmail_manual_login_var.get()),
                'HUPSMS_ENABLED': bool(self.hupsms_enabled_var.get()),
                'HUPSMS_API_KEY': self.entry_hupsms_api_key.get().strip() if self.hupsms_enabled_var.get() else '',
                'HUPSMS_SERVICE_ID': self.entry_hupsms_service_id.get().strip(),
                **self._captcha_config(),
            }

        return {
            'MODE': 'clone',
            'BROWSER_PROVIDER': browser_provider,
            'FAST_WHITE_CAPTCHA_HEADLESS': bool(self.fast_white_captcha_var.get()),
            'GOOGLE_SHEET_URL': self.entry_sheet_url.get(),
            'SHEET_NAME': self.entry_sheet_name.get(),
            'START_ROW': start_row,
            'END_ROW': end_row,
            'ROW_LIST': row_list,
            'MAX_THREADS': max_threads,
            'GOOGLE_SERVICE_ACCOUNT_FILE': self.entry_sa.get(),
            'NEW_HOTMAIL_PASSWORD': self.entry_hotmail_pass.get(),
            'NEW_SHOPEE_PASSWORD': self.entry_shopee_pass.get(),
            'FB_NO_COOKIE': self.fb_no_cookie_var.get(),
            'FB_SKIP_CAPTCHA': self.fb_skip_captcha_var.get(),
            'SHOPEE_REGION': self.shopee_region_var.get(),
            'HOTMAIL_CHANGE_PASSWORD': self.hotmail_change_pass_var.get(),
            'HOTMAIL_CHANGE_RECOVERY': self.hotmail_change_recovery_var.get(),
            'HOTMAIL_RECOVERY_DOMAIN': self.hotmail_recovery_domain_var.get(),
            'HOTMAIL_FORWARDING_DOMAIN': self.hotmail_forwarding_domain_var.get(),
            **self._captcha_config(),
        }

    def update_progress(self, current, total):
        def _update():
            pct = (current / total) * 100 if total > 0 else 0
            self.progress_var.set(pct)
            self.lbl_progress.config(text=f"Tiến độ: {current}/{total} profiles ({pct:.1f}%)")
        try:
            self.root.after(0, _update)
        except Exception:
            pass

    def add_log(self, message):
        def _add():
            self.log_area.configure(state='normal')
            self.log_area.insert(tk.END, message + '\n')
            self.log_area.configure(state='disabled')
            self.log_area.yview(tk.END)
        try:
            self.root.after(0, _add)
        except Exception:
            pass

    def start_processing(self):
        selected_steps = self.get_selected_steps()
        gui_config = self.get_config()
        has_hotmail_substep = gui_config.get('MODE') == 'clone' and (
            gui_config.get('HOTMAIL_CHANGE_PASSWORD') or gui_config.get('HOTMAIL_CHANGE_RECOVERY')
        )
        if not selected_steps and not has_hotmail_substep:
            messagebox.showerror("Lỗi", "Vui lòng chọn ít nhất 1 thao tác.")
            return

        if (
            gui_config.get('MODE') == 'clone'
            and gui_config.get('HOTMAIL_CHANGE_PASSWORD')
            and not (gui_config.get('NEW_HOTMAIL_PASSWORD') or '').strip()
        ):
            messagebox.showerror("Lỗi", "Vui lòng nhập New Hotmail Password khi chọn 'Đổi Pass'.")
            return

        if (
            gui_config.get('MODE') == 'fone'
            and 1 in selected_steps
            and not (gui_config.get('OTPGMAIL_API_KEY') or '').strip()
        ):
            messagebox.showerror(
                "Lỗi",
                "Vui lòng nhập OTPGmail API Key (https://otpgmail.net/) để thuê số điện thoại ở Bước 1.",
            )
            return

        self._save_settings()
        if gui_config.get('MODE') == 'gmail' and gui_config.get('GMAIL_MANUAL_LOGIN'):
            gui_config['MANUAL_LOGIN_PROMPT'] = self.prompt_manual_gmail_login
        
        self.btn_start.config(state=tk.DISABLED)
        self._stop_requested = False
        self.btn_stop.config(text="DỪNG (hết dòng)", state=tk.NORMAL)
        self.stop_flag.clear()
        self.log_area.configure(state='normal')
        self.log_area.delete(1.0, tk.END)
        self.log_area.configure(state='disabled')
        
        self.processing_thread = threading.Thread(
            target=self._run_processing,
            args=(gui_config, selected_steps)
        )
        self.processing_thread.daemon = True
        self.processing_thread.start()
        
    def stop_processing(self):
        """
        Nút DỪNG 2 nấc:
          - Lần 1: dừng MỀM — không nhận dòng mới, các luồng ĐANG MỞ PROFILE chạy nốt dòng của nó.
          - Lần 2: dừng NGAY — đóng mọi trình duyệt đang mở, cắt luôn dòng đang chạy.
        """
        if not getattr(self, "_stop_requested", False):
            self._stop_requested = True
            self.add_log(
                "Đã yêu cầu dừng (lần 1): các luồng đang mở profile sẽ chạy hết dòng hiện tại. "
                "Bấm DỪNG lần nữa để dừng ngay."
            )
            self.btn_stop.config(text="DỪNG NGAY")
            self.stop_flag.set()
            return

        # Lần 2: dừng ngay (chạy ở luồng nền để không treo cửa sổ GUI)
        self.add_log("DỪNG NGAY: đang đóng toàn bộ trình duyệt đang mở...")
        self.btn_stop.config(state=tk.DISABLED, text="DỪNG NGAY")
        callback = getattr(self, "force_stop_callback", None)
        if callback:
            def _do_force_stop():
                try:
                    count = callback("người dùng bấm DỪNG lần 2")
                    self.add_log(f"Đã đóng {count} trình duyệt.")
                except Exception as exc:
                    self.add_log(f"Lỗi khi dừng ngay: {exc}")
            threading.Thread(target=_do_force_stop, daemon=True).start()
        else:
            self.add_log("Không có hàm dừng ngay — chỉ đặt cờ dừng.")


    def _run_processing(self, gui_config, selected_steps):
        try:
            if self.process_func is None:
                self.add_log("Lỗi: Chưa set hàm xử lý (process_func)")
                return
            self.process_func(
                gui_config=gui_config,
                selected_steps=selected_steps,
                stop_flag=self.stop_flag,
                progress_callback=self.update_progress,
                log_callback=self.add_log
            )
        except Exception as e:
            self.add_log(f"Lỗi: {str(e)}")
        finally:
            def _reset_btns():
                self.btn_start.config(state=tk.NORMAL)
                self.btn_stop.config(state=tk.DISABLED)
                self.add_log("Hoàn tất / Đã dừng.")
            self.root.after(0, _reset_btns)
