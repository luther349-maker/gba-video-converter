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

/// Turn encoder stage names into short, plain-language progress text.
fn friendly_stage(stage: &str) -> String {
    let lower = stage.to_ascii_lowercase();
    if lower.contains("extracting video") {
        "Reading video frames".to_string()
    } else if lower.contains("extracting gsm")
        || (lower.contains("audio") && lower.contains("extract"))
    {
        "Preparing audio".to_string()
    } else if lower.contains("scene detection") || lower.contains("palettes") {
        "Analyzing colors and scenes".to_string()
    } else if lower.contains("mixing all lambda") {
        "Choosing the best result and building the ROM".to_string()
    } else if lower.contains("encoding frames") {
        if lower.contains("best") || lower.contains("lambda") {
            "Encoding video (comparing quality levels)".to_string()
        } else {
            "Encoding video".to_string()
        }
    } else if lower.contains("building gba rom") || lower.contains("finalizing") {
        "Building the GBA ROM".to_string()
    } else if lower.contains("starting") {
        "Starting".to_string()
    } else if lower.contains("done") {
        "Finishing".to_string()
    } else {
        stage.to_string()
    }
}

fn main() -> eframe::Result {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if !args.is_empty() {
        std::process::exit(run_cli(&args));
    }
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([840.0, 720.0])
            .with_min_inner_size([640.0, 520.0])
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
    let mut boot_animation = true;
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
            "--boot" => boot_animation = true,
            "--no-boot" => boot_animation = false,
            "-h" | "--help" => {
                println!(
                    "Usage: gba-video-converter [--cli -i INPUT -o OUTPUT_DIR [--title TITLE] [--fast|--max-quality] [--boot|--no-boot]]\n\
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
        boot_animation,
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
        let (title, hint) = match self.target {
            BrowseTarget::InputFile => (
                "Choose your video",
                "Click a folder to open it, or click a video file to select it.",
            ),
            BrowseTarget::OutputDir => (
                "Choose where to save the ROMs",
                "Open the folder you want, then click “Use this folder”.",
            ),
        };
        ui.heading(title);
        ui.label(RichText::new(hint).weak());
        ui.add_space(6.0);

        ui.horizontal(|ui| {
            if ui
                .add_enabled(self.dir.parent().is_some(), egui::Button::new("Up one level"))
                .clicked()
            {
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
        });
        ui.horizontal(|ui| {
            ui.label("Location:");
            let resp = ui.add(
                egui::TextEdit::singleline(&mut self.path_text)
                    .desired_width((ui.available_width() - 64.0).max(160.0)),
            );
            let enter = resp.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter));
            if enter || ui.button("Go").clicked() {
                let p = PathBuf::from(self.path_text.trim());
                if p.is_dir() {
                    self.go_dir(p);
                } else {
                    self.error = Some("That folder does not exist.".to_string());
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
            .max_height(340.0)
            .auto_shrink([false, false])
            .show(ui, |ui| {
                if self.entries.is_empty() && self.error.is_none() {
                    ui.label(RichText::new("This folder is empty.").weak());
                }
                for entry in &self.entries {
                    if entry.is_dir {
                        if ui
                            .selectable_label(false, format!("Folder   {}/", entry.name))
                            .clicked()
                        {
                            nav = Some(entry.path.clone());
                        }
                    } else if self.target == BrowseTarget::InputFile {
                        if ui.selectable_label(false, &entry.name).clicked() {
                            choose = Some(entry.path.clone());
                        }
                    } else {
                        let _ = ui.add_enabled(
                            false,
                            egui::Label::new(RichText::new(&entry.name).weak()),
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
                if ui
                    .add(egui::Button::new(RichText::new("Use this folder").strong()))
                    .clicked()
                {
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
    boot_animation: bool,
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
            Ok(_) => "Ready to convert.".to_string(),
            Err(e) => format!("Setup error: {e}"),
        };
        Self {
            input_path: String::new(),
            output_dir: String::new(),
            title: String::new(),
            max_quality: true,
            boot_animation: true,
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
        let window_title = match browser.target {
            BrowseTarget::InputFile => "Select input video",
            BrowseTarget::OutputDir => "Select output folder",
        };
        egui::Window::new(window_title)
            .collapsible(false)
            .resizable(true)
            .default_width(580.0)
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
            boot_animation: self.boot_animation,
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
                    let stage = friendly_stage(&stage);
                    self.status = if parts > 1 {
                        format!("Part {part} of {parts}: {stage}")
                    } else {
                        stage
                    };
                }
                WorkerMsg::Finished { outputs, cancelled } => {
                    self.running = false;
                    self.cancel = None;
                    if cancelled {
                        self.status = "Conversion cancelled.".to_string();
                        self.push_log("Cancelled.".to_string());
                    } else {
                        self.progress = 1.0;
                        self.outputs = outputs.clone();
                        let noun = if outputs.len() == 1 { "ROM" } else { "ROMs" };
                        self.status = format!("Finished — created {} {noun}.", outputs.len());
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
        let mut pick_input = false;
        let mut pick_output = false;
        let resources_ok = self.resources.is_ok();

        egui::CentralPanel::default().show(root, |ui| {
            egui::ScrollArea::vertical()
                .auto_shrink([false, false])
                .show(ui, |ui| {
                    ui.add_space(4.0);
                    ui.heading(RichText::new("GBA Video Converter").size(26.0).strong());
                    ui.label(
                        RichText::new(
                            "Turn any video into one or more 32 MB Game Boy Advance ROMs \
                             with native 240×160 picture and GSM sound.",
                        )
                        .size(14.0),
                    );
                    ui.add_space(12.0);

                    egui::Frame::group(ui.style()).show(ui, |ui| {
                        ui.set_width(ui.available_width());
                        ui.label(RichText::new("1. Choose your video").strong().size(15.0));
                        ui.label(
                            RichText::new(
                                "Pick any video file your computer can play — MP4, MKV, MOV, \
                                 WebM, and more.",
                            )
                            .small()
                            .weak(),
                        );
                        ui.add_space(6.0);
                        ui.horizontal(|ui| {
                            let button_width = 92.0;
                            let field_width =
                                (ui.available_width() - button_width - 10.0).max(160.0);
                            ui.add_enabled_ui(!self.running, |ui| {
                                ui.add(
                                    egui::TextEdit::singleline(&mut self.input_path)
                                        .desired_width(field_width)
                                        .hint_text("No video selected yet"),
                                );
                                if ui.button("Browse…").clicked() {
                                    pick_input = true;
                                }
                            });
                        });
                    });

                    ui.add_space(8.0);
                    egui::Frame::group(ui.style()).show(ui, |ui| {
                        ui.set_width(ui.available_width());
                        ui.label(
                            RichText::new("2. Output folder and ROM title")
                                .strong()
                                .size(15.0),
                        );
                        ui.add_space(6.0);
                        ui.label("Output folder");
                        ui.horizontal(|ui| {
                            let button_width = 92.0;
                            let field_width =
                                (ui.available_width() - button_width - 10.0).max(160.0);
                            ui.add_enabled_ui(!self.running, |ui| {
                                ui.add(
                                    egui::TextEdit::singleline(&mut self.output_dir)
                                        .desired_width(field_width)
                                        .hint_text("Folder where the .gba files will be saved"),
                                );
                                if ui.button("Browse…").clicked() {
                                    pick_output = true;
                                }
                            });
                        });
                        ui.label(
                            RichText::new("The finished .gba ROM files are saved here.")
                                .small()
                                .weak(),
                        );

                        ui.add_space(8.0);
                        ui.label("ROM title");
                        ui.horizontal(|ui| {
                            ui.add_enabled(
                                !self.running,
                                egui::TextEdit::singleline(&mut self.title)
                                    .desired_width(200.0)
                                    .char_limit(12)
                                    .hint_text("Up to 12 characters"),
                            );
                            let count = self.title.chars().count();
                            ui.label(
                                RichText::new(format!("{count}/12 characters")).small().weak(),
                            );
                        });
                        ui.label(
                            RichText::new(
                                "Shown in the GBA menu. Letters, numbers, and basic \
                                 punctuation work best.",
                            )
                            .small()
                            .weak(),
                        );
                    });

                    ui.add_space(8.0);
                    egui::Frame::group(ui.style()).show(ui, |ui| {
                        ui.set_width(ui.available_width());
                        ui.label(RichText::new("3. Choose quality").strong().size(15.0));
                        ui.add_space(2.0);
                        ui.add_enabled_ui(!self.running, |ui| {
                            ui.radio_value(
                                &mut self.max_quality,
                                true,
                                RichText::new("Best quality (recommended)").strong(),
                            );
                            ui.label(
                                RichText::new(
                                    "Compares 8 quality levels and picks the best result for \
                                     each part. Takes longer.",
                                )
                                .small()
                                .weak(),
                            );
                            ui.add_space(4.0);
                            ui.radio_value(
                                &mut self.max_quality,
                                false,
                                RichText::new("Fast").strong(),
                            );
                            ui.label(
                                RichText::new(
                                    "Encodes in a single quick pass. Good for previews or \
                                     slower computers.",
                                )
                                .small()
                                .weak(),
                            );
                            ui.add_space(8.0);
                            ui.checkbox(
                                &mut self.boot_animation,
                                RichText::new("GBA-style GVX1 boot animation and chime").strong(),
                            );
                            ui.label(
                                RichText::new(
                                    "Shows the original GVX1 / VIDEO startup animation and \
                                     plays the startup chime before the video.",
                                )
                                .small()
                                .weak(),
                            );
                        });
                    });

                    ui.add_space(8.0);
                    ui.label(RichText::new("Every GBA ROM:").strong());
                    ui.indent("fixed_info", |ui| {
                        ui.label("• is exactly 32 MB and works in emulators and flash carts");
                        ui.label(
                            "• plays at 240×160 pixels, 14.93 frames per second, with GSM audio",
                        );
                        ui.label(
                            "• holds about 25 minutes; longer videos become _part01.gba, \
                             _part02.gba, and so on",
                        );
                    });

                    if let Err(e) = &self.resources {
                        ui.add_space(6.0);
                        ui.colored_label(
                            Color32::from_rgb(220, 70, 70),
                            format!("Setup error: {e}"),
                        );
                    }

                    ui.add_space(10.0);
                    ui.horizontal(|ui| {
                        let can_start = !self.running
                            && resources_ok
                            && !self.input_path.trim().is_empty();
                        let convert = egui::Button::new(
                            RichText::new("Convert to GBA ROM").strong(),
                        )
                        .min_size(egui::vec2(210.0, 36.0));
                        if ui.add_enabled(can_start, convert).clicked() {
                            start_clicked = true;
                        }
                        if self.running {
                            let cancel = egui::Button::new("Cancel")
                                .min_size(egui::vec2(96.0, 36.0));
                            if ui.add(cancel).clicked() {
                                cancel_clicked = true;
                            }
                        } else if !resources_ok {
                            ui.label(RichText::new("Converter tools are missing.").weak());
                        } else if self.input_path.trim().is_empty() {
                            ui.label(RichText::new("Start by choosing a video above.").weak());
                        }
                    });

                    ui.add_space(8.0);
                    ui.add(
                        egui::ProgressBar::new(self.progress)
                            .show_percentage()
                            .text(self.status.clone())
                            .animate(self.running),
                    );

                    if !self.outputs.is_empty() && !self.running {
                        ui.add_space(10.0);
                        egui::Frame::group(ui.style()).show(ui, |ui| {
                            ui.set_width(ui.available_width());
                            let noun = if self.outputs.len() == 1 { "ROM" } else { "ROMs" };
                            ui.label(
                                RichText::new(format!(
                                    "Finished — created {} {noun}",
                                    self.outputs.len()
                                ))
                                .strong()
                                .size(15.0),
                            );
                            ui.add_space(4.0);
                            for o in &self.outputs {
                                ui.label(
                                    RichText::new(o.display().to_string()).monospace(),
                                );
                            }
                            ui.add_space(6.0);
                            if ui.button("Open output folder").clicked() {
                                if let Some(parent) =
                                    self.outputs.first().and_then(|p| p.parent())
                                {
                                    open_folder(parent);
                                }
                            }
                        });
                    }

                    ui.add_space(10.0);
                    egui::CollapsingHeader::new(RichText::new("Technical log").strong())
                        .default_open(true)
                        .show(ui, |ui| {
                            egui::Frame::group(ui.style()).show(ui, |ui| {
                                ui.set_width(ui.available_width());
                                egui::ScrollArea::vertical()
                                    .id_salt("log_scroll")
                                    .max_height(170.0)
                                    .auto_shrink([false, false])
                                    .stick_to_bottom(true)
                                    .show(ui, |ui| {
                                        if self.logs.is_empty() {
                                            ui.label(
                                                RichText::new(
                                                    "Detailed progress messages will appear here.",
                                                )
                                                .weak(),
                                            );
                                        } else {
                                            let text = self
                                                .logs
                                                .iter()
                                                .cloned()
                                                .collect::<Vec<_>>()
                                                .join("\n");
                                            ui.add(
                                                egui::Label::new(
                                                    RichText::new(text)
                                                        .monospace()
                                                        .size(11.0),
                                                )
                                                .wrap_mode(egui::TextWrapMode::Extend),
                                            );
                                        }
                                    });
                            });
                        });
                    ui.add_space(8.0);
                });
        });

        if pick_input {
            self.open_browser(BrowseTarget::InputFile);
        }
        if pick_output {
            self.open_browser(BrowseTarget::OutputDir);
        }
        if start_clicked {
            self.start_convert();
        }
        if cancel_clicked {
            if let Some(c) = &self.cancel {
                c.store(true, Ordering::Relaxed);
                self.status = "Cancelling…".to_string();
            }
        }
        self.show_browser(&ctx);
    }
}
