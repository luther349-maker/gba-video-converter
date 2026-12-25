mod pipeline;

use eframe::egui::{self, Color32, RichText};
use pipeline::{JobSpec, Resources, WorkerMsg};
use std::collections::VecDeque;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver};
use std::sync::Arc;
use std::time::Duration;

fn home_dir() -> Option<PathBuf> {
    if let Some(home) = std::env::var_os("HOME") {
        let path = PathBuf::from(home);
        if path.is_dir() {
            return Some(path);
        }
    }
    if let Some(profile) = std::env::var_os("USERPROFILE") {
        let path = PathBuf::from(profile);
        if path.is_dir() {
            return Some(path);
        }
    }
    match (std::env::var_os("HOMEDRIVE"), std::env::var_os("HOMEPATH")) {
        (Some(drive), Some(rest)) => {
            let path = PathBuf::from(format!(
                "{}{}",
                drive.to_string_lossy(),
                rest.to_string_lossy()
            ));
            if path.is_dir() {
                return Some(path);
            }
        }
        _ => {}
    }
    None
}

fn default_browse_dir() -> PathBuf {
    home_dir()
        .or_else(|| std::env::current_dir().ok())
        .unwrap_or_else(|| PathBuf::from(std::path::MAIN_SEPARATOR.to_string()))
}

fn open_folder(path: &Path) {
    #[cfg(target_os = "windows")]
    let _ = std::process::Command::new("explorer").arg(path).spawn();
    #[cfg(target_os = "macos")]
    let _ = std::process::Command::new("open").arg(path).spawn();
    #[cfg(all(unix, not(target_os = "macos")))]
    let _ = std::process::Command::new("xdg-open").arg(path).spawn();
}

fn main() -> eframe::Result {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if !args.is_empty() {
        std::process::exit(run_cli(&args));
    }
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([780.0, 680.0])
            .with_min_inner_size([620.0, 520.0])
            .with_title("GBA Video Converter"),
        ..Default::default()
    };
    eframe::run_native(
        "GBA Video Converter",
        options,
        Box::new(|cc| Ok(Box::new(ConverterApp::new(cc)))),
    )
}

fn run_cli(args: &[String]) -> i32 {
    let mut input = String::new();
    let mut output = String::new();
    let mut title = String::new();
    let mut max_quality = true;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--cli" => {}
            "-i" | "--input" => {
                i += 1;
                if let Some(v) = args.get(i) {
                    input = v.clone();
                }
            }
            "-o" | "--output" => {
                i += 1;
                if let Some(v) = args.get(i) {
                    output = v.clone();
                }
            }
            "--title" => {
                i += 1;
                if let Some(v) = args.get(i) {
                    title = v.clone();
                }
            }
            "--fast" => max_quality = false,
            "--max-quality" => max_quality = true,
            "-h" | "--help" => {
                println!(
                    "Usage: gba-video-converter [--cli -i INPUT -o OUTPUT_DIR [--title TITLE] [--fast|--max-quality]]\n\
                     With no arguments, starts the GUI."
                );
                return 0;
            }
            other => {
                eprintln!("unknown argument: {other}");
                return 2;
            }
        }
        i += 1;
    }
    if input.is_empty() || output.is_empty() {
        eprintln!("CLI mode requires -i INPUT and -o OUTPUT_DIR (or omit all args for GUI)");
        return 2;
    }
    let resources = match Resources::discover() {
        Ok(r) => r,
        Err(e) => {
            eprintln!("Setup error: {e}");
            return 1;
        }
    };
    let input_path = PathBuf::from(&input);
    let fallback_title = input_path
        .file_stem()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_else(|| "GBA VIDEO".to_string());
    let spec = JobSpec {
        input: input_path,
        output_dir: PathBuf::from(&output),
        title: pipeline::sanitize_title(&title, &fallback_title),
        max_quality,
        resources,
    };
    let (tx, rx) = mpsc::channel();
    let cancel = Arc::new(AtomicBool::new(false));
    pipeline::start_job(spec, tx, cancel);
    let mut last_status = String::new();
    loop {
        match rx.recv() {
            Ok(WorkerMsg::Log(line)) => println!("{line}"),
            Ok(WorkerMsg::Progress {
                part,
                parts,
                pass,
                passes,
                stage,
                fraction,
            }) => {
                let pass_frac = ((pass.saturating_sub(1)) as f32 + fraction.clamp(0.0, 1.0))
                    / passes.max(1) as f32;
                let overall =
                    ((part.saturating_sub(1)) as f32 + pass_frac) / parts.max(1) as f32;
                let status = format!(
                    "[{}/{}] {:.0}% {}",
                    part,
                    parts,
                    overall * 100.0,
                    stage
                );
                if status != last_status {
                    eprintln!("{status}");
                    last_status = status;
                }
            }
            Ok(WorkerMsg::Finished { outputs, cancelled }) => {
                if cancelled {
                    eprintln!("Cancelled.");
                    return 130;
                }
                for o in outputs {
                    println!("Created {}", o.display());
                }
                return 0;
            }
            Ok(WorkerMsg::Error(err)) => {
                eprintln!("Error: {err}");
                return 1;
            }
            Err(_) => return 1,
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum BrowseTarget {
    InputFile,
    OutputDir,
}

struct BrowserEntry {
    name: String,
    path: PathBuf,
    is_dir: bool,
}

struct FileBrowser {
    target: BrowseTarget,
    dir: PathBuf,
    path_text: String,
    entries: Vec<BrowserEntry>,
    error: Option<String>,
    done: bool,
    cancel: bool,
}

enum BrowserAction {
    None,
    Chosen(PathBuf),
}

impl FileBrowser {
    fn new(target: BrowseTarget, start: PathBuf) -> Self {
        let mut b = Self {
            target,
            dir: start,
            path_text: String::new(),
            entries: Vec::new(),
            error: None,
            done: false,
            cancel: false,
        };
        if !b.dir.is_dir() {
            b.dir = default_browse_dir();
        }
        b.refresh();
        b
    }

    fn refresh(&mut self) {
        self.entries.clear();
        self.error = None;
        match fs::read_dir(&self.dir) {
            Ok(rd) => {
                for e in rd.filter_map(Result::ok) {
                    let path = e.path();
                    let name = e.file_name().to_string_lossy().to_string();
                    let is_dir = path.is_dir();
                    self.entries.push(BrowserEntry { name, path, is_dir });
                }
                self.entries.sort_by(|a, b| {
                    b.is_dir
                        .cmp(&a.is_dir)
                        .then_with(|| a.name.to_lowercase().cmp(&b.name.to_lowercase()))
                });
                self.path_text = self.dir.display().to_string();
            }
            Err(e) => {
                self.error = Some(format!("Cannot open folder: {e}"));
            }
        }
    }

    fn go_dir(&mut self, path: PathBuf) {
        if path.is_dir() {
            self.dir = path;
            self.refresh();
        }
    }

    fn show(&mut self, ui: &mut egui::Ui) -> BrowserAction {
        let title = match self.target {
            BrowseTarget::InputFile => "Choose input video",
            BrowseTarget::OutputDir => "Choose output folder",
        };
        ui.heading(title);
        ui.add_space(4.0);

        let mut select_here = false;
        ui.horizontal(|ui| {
            if ui.button("Up").clicked() {
                if let Some(parent) = self.dir.parent() {
                    let parent = parent.to_path_buf();
                    self.go_dir(parent);
                }
            }
            if ui.button("Home").clicked() {
                if let Some(home) = home_dir() {
                    self.go_dir(home);
                }
            }
            if self.target == BrowseTarget::OutputDir && ui.button("Select this folder").clicked() {
                select_here = true;
            }
        });
        if select_here {
            self.done = true;
            return BrowserAction::Chosen(self.dir.clone());
        }
        ui.horizontal(|ui| {
            ui.label("Folder:");
            let resp = ui.add(
                egui::TextEdit::singleline(&mut self.path_text)
                    .desired_width(ui.available_width() - 70.0),
            );
            let enter = resp.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter));
            if enter || ui.button("Go").clicked() {
                let p = PathBuf::from(self.path_text.trim());
                if p.is_dir() {
                    self.go_dir(p);
                } else {
                    self.error = Some("Not a folder".to_string());
                }
            }
        });
        if let Some(err) = &self.error {
            ui.colored_label(Color32::from_rgb(220, 70, 70), err);
        }
        ui.separator();
        let mut nav: Option<PathBuf> = None;
        let mut choose: Option<PathBuf> = None;
        egui::ScrollArea::vertical()
            .max_height(360.0)
            .auto_shrink([false, false])
            .show(ui, |ui| {
                if self.dir.parent().is_some() {
                    if ui.selectable_label(false, ".. (parent)").clicked() {
                        nav = self.dir.parent().map(Path::to_path_buf);
                    }
                }
                for entry in &self.entries {
                    if entry.is_dir {
                        if ui
                            .selectable_label(false, format!("[DIR]  {}", entry.name))
                            .clicked()
                        {
                            nav = Some(entry.path.clone());
                        }
                    } else if self.target == BrowseTarget::InputFile {
                        if ui
                            .selectable_label(false, format!("       {}", entry.name))
                            .clicked()
                        {
                            choose = Some(entry.path.clone());
                        }
                    } else {
                        let _ = ui.add_enabled(
                            false,
                            egui::Label::new(format!("       {}", entry.name)),
                        );
                    }
                }
            });
        if let Some(p) = nav {
            self.go_dir(p);
        }
        let mut action = BrowserAction::None;
        if let Some(p) = choose {
            self.done = true;
            action = BrowserAction::Chosen(p);
        }
        ui.separator();
        ui.horizontal(|ui| {
            if ui.button("Cancel").clicked() {
                self.cancel = true;
                self.done = true;
            }
            if self.target == BrowseTarget::OutputDir {
                if ui.button("Use current folder").clicked() {
                    self.done = true;
                    action = BrowserAction::Chosen(self.dir.clone());
                }
            }
        });
        action
    }
}

struct ConverterApp {
    input_path: String,
    output_dir: String,
    title: String,
    max_quality: bool,
    running: bool,
    status: String,
    progress: f32,
    logs: VecDeque<String>,
    rx: Option<Receiver<WorkerMsg>>,
    cancel: Option<Arc<AtomicBool>>,
    outputs: Vec<PathBuf>,
    browser: Option<FileBrowser>,
    resources: Result<Resources, String>,
}

impl ConverterApp {
    fn new(_cc: &eframe::CreationContext<'_>) -> Self {
        let resources = Resources::discover();
        let status = match &resources {
            Ok(r) => format!(
                "Ready. Python: {}. Maximum 25 minutes per ROM; longer videos split automatically.",
                r.python.display()
            ),
            Err(e) => format!("Setup error: {e}"),
        };
        Self {
            input_path: String::new(),
            output_dir: String::new(),
            title: String::new(),
            max_quality: true,
            running: false,
            status,
            progress: 0.0,
            logs: VecDeque::new(),
            rx: None,
            cancel: None,
            outputs: Vec::new(),
            browser: None,
            resources,
        }
    }

    fn push_log(&mut self, line: String) {
        self.logs.push_back(line);
        while self.logs.len() > 600 {
            self.logs.pop_front();
        }
    }

    fn open_browser(&mut self, target: BrowseTarget) {
        let start = match target {
            BrowseTarget::InputFile => {
                let p = PathBuf::from(self.input_path.trim());
                if p.is_file() {
                    p.parent().map(Path::to_path_buf).unwrap_or_default()
                } else if p.is_dir() {
                    p
                } else if !self.output_dir.trim().is_empty() {
                    PathBuf::from(self.output_dir.trim())
                } else {
                    default_browse_dir()
                }
            }
            BrowseTarget::OutputDir => {
                let p = PathBuf::from(self.output_dir.trim());
                if p.is_dir() {
                    p
                } else if !self.input_path.trim().is_empty() {
                    PathBuf::from(self.input_path.trim())
                        .parent()
                        .map(Path::to_path_buf)
                        .unwrap_or_else(|| PathBuf::from("."))
                } else {
                    default_browse_dir()
                }
            }
        };
        self.browser = Some(FileBrowser::new(target, start));
    }

    fn show_browser(&mut self, ctx: &egui::Context) {
        let Some(mut browser) = self.browser.take() else {
            return;
        };
        let mut open = true;
        let mut action = BrowserAction::None;
        egui::Window::new("Browse")
            .collapsible(false)
            .resizable(true)
            .default_width(560.0)
            .open(&mut open)
            .show(ctx, |ui| {
                action = browser.show(ui);
            });
        if let BrowserAction::Chosen(path) = action {
            match browser.target {
                BrowseTarget::InputFile => {
                    self.input_path = path.display().to_string();
                    if self.output_dir.trim().is_empty() {
                        if let Some(parent) = path.parent() {
                            self.output_dir = parent.display().to_string();
                        }
                    }
                    if self.title.trim().is_empty() {
                        if let Some(stem) = path.file_stem() {
                            self.title = pipeline::sanitize_title(
                                &stem.to_string_lossy(),
                                "GBA VIDEO",
                            )
                            .trim()
                            .to_string();
                        }
                    }
                }
                BrowseTarget::OutputDir => {
                    self.output_dir = path.display().to_string();
                }
            }
        }
        if open && !browser.done && !browser.cancel {
            self.browser = Some(browser);
        }
    }

    fn start_convert(&mut self) {
        let input = PathBuf::from(self.input_path.trim());
        if self.input_path.trim().is_empty() {
            self.status = "Please choose an input video.".to_string();
            return;
        }
        if !input.is_file() {
            self.status = format!("Input file not found: {}", input.display());
            return;
        }
        let mut output_dir = PathBuf::from(self.output_dir.trim());
        if self.output_dir.trim().is_empty() {
            output_dir = input
                .parent()
                .map(Path::to_path_buf)
                .unwrap_or_else(|| PathBuf::from("."));
            self.output_dir = output_dir.display().to_string();
        }
        let res = match &self.resources {
            Ok(r) => r.clone(),
            Err(e) => {
                self.status = format!("Setup error: {e}");
                return;
            }
        };
        let title = pipeline::sanitize_title(
            &self.title,
            &input
                .file_stem()
                .map(|s| s.to_string_lossy().to_string())
                .unwrap_or_else(|| "GBA VIDEO".to_string()),
        );
        let spec = JobSpec {
            input,
            output_dir,
            title,
            max_quality: self.max_quality,
            resources: res,
        };
        let (tx, rx) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(false));
        self.rx = Some(rx);
        self.cancel = Some(cancel.clone());
        self.running = true;
        self.progress = 0.0;
        self.outputs.clear();
        self.logs.clear();
        self.status = "Starting...".to_string();
        self.push_log("Starting conversion...".to_string());
        pipeline::start_job(spec, tx, cancel);
    }

    fn poll_worker(&mut self, ctx: &egui::Context) {
        let mut messages = Vec::new();
        if let Some(rx) = &self.rx {
            while let Ok(msg) = rx.try_recv() {
                messages.push(msg);
            }
        }
        for msg in messages {
            match msg {
                WorkerMsg::Log(line) => self.push_log(line),
                WorkerMsg::Progress {
                    part,
                    parts,
                    pass,
                    passes,
                    stage,
                    fraction,
                } => {
                    let pass_frac =
                        ((pass.saturating_sub(1)) as f32 + fraction.clamp(0.0, 1.0))
                            / passes.max(1) as f32;
                    let overall =
                        ((part.saturating_sub(1)) as f32 + pass_frac) / parts.max(1) as f32;
                    self.progress = overall.clamp(0.0, 1.0);
                    self.status = format!(
                        "ROM {}/{} | {} ({:.0}%)",
                        part,
                        parts,
                        stage,
                        overall * 100.0
                    );
                }
                WorkerMsg::Finished { outputs, cancelled } => {
                    self.running = false;
                    self.cancel = None;
                    if cancelled {
                        self.status = "Cancelled.".to_string();
                        self.push_log("Cancelled.".to_string());
                    } else {
                        self.progress = 1.0;
                        self.outputs = outputs.clone();
                        self.status = format!("Done! Created {} ROM(s).", outputs.len());
                        for o in &outputs {
                            self.push_log(format!("Output: {}", o.display()));
                        }
                    }
                }
                WorkerMsg::Error(err) => {
                    self.running = false;
                    self.cancel = None;
                    self.status = format!("Error: {err}");
                    self.push_log(format!("ERROR: {err}"));
                }
            }
        }
        if self.running {
            ctx.request_repaint_after(Duration::from_millis(100));
        }
    }
}

impl eframe::App for ConverterApp {
    fn ui(&mut self, root: &mut egui::Ui, _frame: &mut eframe::Frame) {
        let ctx = root.ctx().clone();
        self.poll_worker(&ctx);
        let mut start_clicked = false;
        let mut cancel_clicked = false;

        egui::CentralPanel::default().show(root, |ui| {
            ui.heading("GBA Video Converter");
            ui.label(
                "Convert any video into one or more 32 MB Game Boy Advance ROMs. \
                 Video is encoded at native 240×160 (1:1, no upscaling) with GSM audio; \
                 videos longer than 25 minutes are split into multiple ROMs.",
            );
            ui.add_space(8.0);

            egui::Grid::new("paths")
                .num_columns(3)
                .spacing([8.0, 8.0])
                .show(ui, |ui| {
                    ui.label("Input video:");
                    ui.add_enabled(
                        !self.running,
                        egui::TextEdit::singleline(&mut self.input_path)
                            .desired_width(480.0)
                            .hint_text("/path/to/video.mp4"),
                    );
                    if ui.add_enabled(!self.running, egui::Button::new("Browse...")).clicked() {
                        self.open_browser(BrowseTarget::InputFile);
                    }
                    ui.end_row();

                    ui.label("Output folder:");
                    ui.add_enabled(
                        !self.running,
                        egui::TextEdit::singleline(&mut self.output_dir)
                            .desired_width(480.0)
                            .hint_text("folder for .gba files"),
                    );
                    if ui.add_enabled(!self.running, egui::Button::new("Browse...")).clicked() {
                        self.open_browser(BrowseTarget::OutputDir);
                    }
                    ui.end_row();

                    ui.label("ROM title:");
                    ui.add_enabled(
                        !self.running,
                        egui::TextEdit::singleline(&mut self.title)
                            .desired_width(160.0)
                            .char_limit(12)
                            .hint_text("up to 12 chars"),
                    );
                    ui.label("Written in the cart header (ASCII, max 12 chars).");
                    ui.end_row();
                });

            ui.add_space(4.0);
            ui.add_enabled(
                !self.running,
                egui::Checkbox::new(
                    &mut self.max_quality,
                    "Maximum quality (8-pass λ mix, much slower)",
                ),
            )
            .on_hover_text(
                "On: encodes eight quality candidates and mixes them per GOP for the best PSNR. \
                 Off: single-pass automatically budgeted encode (faster, lower quality).",
            );
            ui.label(
                "Fixed settings: 32 MB cartridge, 14.93 fps, native 240×160 canvas, GSM audio, \
                 up to 25:00 per ROM (split into _part01.gba, _part02.gba, ... when longer).",
            );
            if let Err(e) = &self.resources {
                ui.colored_label(Color32::from_rgb(220, 70, 70), format!("Setup error: {e}"));
            }

            ui.add_space(8.0);
            ui.horizontal(|ui| {
                let can_start = !self.running && !self.input_path.trim().is_empty();
                if ui
                    .add_enabled(can_start, egui::Button::new("Convert to GBA ROM"))
                    .clicked()
                {
                    start_clicked = true;
                }
                if self.running {
                    if ui.button("Cancel").clicked() {
                        cancel_clicked = true;
                    }
                }
            });

            ui.add_space(8.0);
            ui.add(
                egui::ProgressBar::new(self.progress)
                    .show_percentage()
                    .text(self.status.clone()),
            );
            if !self.outputs.is_empty() && !self.running {
                ui.add_space(4.0);
                ui.horizontal(|ui| {
                    ui.label(format!(
                        "Created {}:",
                        if self.outputs.len() == 1 { "ROM" } else { "ROMs" }
                    ));
                    for o in &self.outputs {
                        ui.label(RichText::new(o.display().to_string()).strong());
                    }
                });
                ui.horizontal(|ui| {
                    if ui.button("Open output folder").clicked() {
                        if let Some(parent) = self.outputs.first().and_then(|p| p.parent()) {
                            open_folder(parent);
                        }
                    }
                });
            }

            ui.add_space(8.0);
            ui.label("Log:");
            egui::Frame::group(ui.style()).show(ui, |ui| {
                egui::ScrollArea::vertical()
                    .id_salt("log_scroll")
                    .max_height(210.0)
                    .auto_shrink([false, false])
                    .stick_to_bottom(true)
                    .show(ui, |ui| {
                        let text = self.logs.iter().cloned().collect::<Vec<_>>().join("\n");
                        ui.add(
                            egui::Label::new(RichText::new(text).monospace().size(11.0))
                                .wrap_mode(egui::TextWrapMode::Extend),
                        );
                    });
            });
        });

        if start_clicked {
            self.start_convert();
        }
        if cancel_clicked {
            if let Some(c) = &self.cancel {
                c.store(true, Ordering::Relaxed);
                self.status = "Cancelling...".to_string();
            }
        }
        self.show_browser(&ctx);
    }
}
