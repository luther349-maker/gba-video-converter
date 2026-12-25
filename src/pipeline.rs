use std::collections::VecDeque;
use std::env;
use std::fs;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc};
use std::thread;
use std::time::Duration;

pub const MAX_SEGMENT_SECONDS: f64 = 1500.0; // 25 minutes

fn max_segment_seconds() -> f64 {
    env::var("GBA_MAX_SEGMENT_SECONDS")
        .ok()
        .and_then(|v| v.parse::<f64>().ok())
        .filter(|v| v.is_finite() && *v > 0.0)
        .unwrap_or(MAX_SEGMENT_SECONDS)
}
pub const LAMBDAS: [f64; 8] = [50.0, 75.0, 100.0, 150.0, 200.0, 250.0, 300.0, 400.0];
// Native 240x160 frames carry four times the pixels of the old 120x80 passes.
// On long segments the 28 MiB video budget leaves only ~1.3 KB/frame, so the
// rate-distortion lambdas must extend higher to make a 32 MiB ROM possible.
pub const LAMBDAS_LONG: [f64; 8] = [400.0, 600.0, 800.0, 1000.0, 1200.0, 1500.0, 2000.0, 3000.0];

fn lambdas_for_segment(seconds: f64) -> &'static [f64] {
    if seconds > 600.0 {
        &LAMBDAS_LONG
    } else {
        &LAMBDAS
    }
}

#[derive(Clone, Debug)]
pub enum WorkerMsg {
    Log(String),
    Progress { part: usize, parts: usize, pass: usize, passes: usize, stage: String, fraction: f32 },
    Finished { outputs: Vec<PathBuf>, cancelled: bool },
    Error(String),
}

#[derive(Clone)]
pub struct JobSpec {
    pub input: PathBuf,
    pub output_dir: PathBuf,
    pub title: String,
    pub max_quality: bool,
    pub boot_animation: bool,
    pub resources: Resources,
}

#[derive(Clone)]
pub struct Resources {
    #[allow(dead_code)]
    pub resource_root: PathBuf,
    pub encoder_dir: PathBuf,
    pub template: Option<PathBuf>,
    pub python: PathBuf,
    pub python_home: Option<PathBuf>,
    pub bin_dir: Option<PathBuf>,
    #[allow(dead_code)]
    pub ffmpeg: PathBuf,
    pub ffprobe: PathBuf,
    pub cross: Option<String>,
}

impl Resources {
    pub fn discover() -> Result<Self, String> {
        let exe = env::current_exe().map_err(|e| format!("cannot locate app executable: {e}"))?;
        let exe_dir = exe.parent().map(Path::to_path_buf).unwrap_or_default();

        // Resource root: AppImage layout (usr/bin/app -> usr/share/gba-converter)
        // or development checkout (project root).
        let mut roots: Vec<PathBuf> = Vec::new();
        // Windows portable zip keeps encoder/, python/, ffmpeg.exe and the
        // firmware template beside the executable.
        roots.push(exe_dir.clone());
        if let Some(prefix) = exe_dir.parent() {
            roots.push(prefix.join("share/gba-converter"));
        }
        if let Ok(manifest) = env::var("GBA_CONVERTER_ROOT") {
            roots.push(PathBuf::from(manifest));
        }
        roots.push(PathBuf::from(env!("CARGO_MANIFEST_DIR")));
        if let Ok(cwd) = env::current_dir() {
            roots.push(cwd);
        }
        let resource_root = roots
            .into_iter()
            .find(|p| p.join("encoder/encode.py").is_file())
            .ok_or_else(|| "cannot find encoder/encode.py (broken installation)".to_string())?;
        let encoder_dir = resource_root.join("encoder");
        if !encoder_dir.join("mix_gops.py").is_file()
            || !encoder_dir.join("vcodec.py").is_file()
            || !encoder_dir.join("firmware.py").is_file()
        {
            return Err(format!("encoder files missing in {}", encoder_dir.display()));
        }

        let template = [
            resource_root.join("firmware_template.bin"),
            resource_root.join("gba/firmware_template.bin"),
        ]
        .into_iter()
        .find(|p| p.is_file());

        // Prefer binaries shipped beside the app (AppImage usr/bin), then the
        // workspace's local virtualenv, then a Python on PATH.
        let mut python_candidates: Vec<PathBuf> = Vec::new();
        if let Ok(p) = env::var("GBA_PYTHON") {
            python_candidates.push(PathBuf::from(p));
        }
        let exe_names: &[&str] = if cfg!(windows) {
            &["python.exe", "python3.exe"]
        } else {
            &["python3.14", "python3", "python"]
        };
        for name in exe_names {
            let p = exe_dir.join(name);
            if p.is_file() {
                python_candidates.push(p);
            }
        }
        // Portable Windows bundle and AppImage standalone CPython trees.
        for rel in [
            "python/python.exe",
            "python/bin/python.exe",
            "python/bin/python3.12",
            "python/bin/python3",
            "python/bin/python",
            "python/bin/python3.14",
        ] {
            let p = resource_root.join(rel);
            if p.is_file() {
                python_candidates.push(p);
            }
        }
        for rel in [
            ".venv/Scripts/python.exe",
            "venv/Scripts/python.exe",
            ".venv/bin/python",
            "venv/bin/python",
            ".venv/bin/python3",
        ] {
            let p = resource_root.join(rel);
            if p.is_file() {
                python_candidates.push(p);
            }
        }
        for name in ["python3", "python"] {
            if let Some(p) = find_in_path(name) {
                python_candidates.push(p);
            }
        }
        let mut python = None;
        for cand in python_candidates {
            if python_has_modules(&cand) {
                python = Some(cand);
                break;
            }
        }
        let python = python.ok_or_else(|| {
            "No Python interpreter with numpy and Pillow found. The AppImage bundles it; \
             from source create .venv and install numpy and pillow."
                .to_string()
        })?;
        let python_home = detect_python_home(&python);

        let ffmpeg_name = if cfg!(windows) { "ffmpeg.exe" } else { "ffmpeg" };
        let ffprobe_name = if cfg!(windows) { "ffprobe.exe" } else { "ffprobe" };
        let bundled_bin = exe_dir.join(ffmpeg_name).is_file();
        let bin_dir = if bundled_bin { Some(exe_dir.clone()) } else { None };
        let ffmpeg = if bundled_bin {
            exe_dir.join(ffmpeg_name)
        } else {
            PathBuf::from(ffmpeg_name)
        };
        let ffprobe = if exe_dir.join(ffprobe_name).is_file() {
            exe_dir.join(ffprobe_name)
        } else {
            PathBuf::from(ffprobe_name)
        };

        let cross = env::var("GBA_CROSS").ok().or_else(|| {
            let tools = resource_root.join("build/tools");
            if let Ok(rd) = fs::read_dir(&tools) {
                for e in rd.filter_map(Result::ok) {
                    let prefix = e.path().join("bin/arm-none-eabi-");
                    if prefix.with_file_name("arm-none-eabi-gcc").is_file() {
                        return Some(prefix.to_string_lossy().to_string());
                    }
                }
            }
            None
        });

        Ok(Self {
            resource_root,
            encoder_dir,
            template,
            python,
            python_home,
            bin_dir,
            ffmpeg,
            ffprobe,
            cross,
        })
    }

    fn base_command(&self, program: &Path) -> Command {
        let mut cmd = Command::new(program);
        if let Some(dir) = &self.bin_dir {
            let mut paths = vec![dir.clone()];
            if let Some(old) = env::var_os("PATH") {
                paths.extend(env::split_paths(&old));
            }
            if let Ok(joined) = env::join_paths(paths) {
                cmd.env("PATH", joined);
            }
        }
        cmd
    }
}

fn detect_python_home(python: &Path) -> Option<PathBuf> {
    let parent = python.parent()?;
    let mut candidates = vec![parent.to_path_buf()];
    if let Some(grandparent) = parent.parent() {
        candidates.push(grandparent.to_path_buf());
    }
    for prefix in candidates {
        // AppImage: <prefix>/bin/python with <prefix>/lib/pythonX.Y/encodings.
        let lib = prefix.join("lib");
        if lib.is_dir()
            && fs::read_dir(&lib)
                .map(|it| {
                    it.filter_map(Result::ok).any(|e| {
                        e.file_name().to_string_lossy().starts_with("python")
                            && e.path().join("encodings/__init__.py").is_file()
                    })
                })
                .unwrap_or(false)
        {
            return Some(prefix);
        }
        // Windows standalone CPython: <prefix>/python.exe with <prefix>/Lib/encodings.
        if prefix.join("Lib/encodings/__init__.py").is_file() {
            return Some(prefix);
        }
    }
    None
}

fn find_in_path(name: &str) -> Option<PathBuf> {
    let paths = env::var_os("PATH")?;
    let extensions: &[&str] = if cfg!(windows) {
        &["", ".exe", ".bat", ".cmd", ".com"]
    } else {
        &[""]
    };
    for dir in env::split_paths(&paths) {
        for ext in extensions {
            let p = dir.join(format!("{name}{ext}"));
            if p.is_file() {
                return Some(p);
            }
        }
    }
    None
}

fn python_has_modules(python: &Path) -> bool {
    Command::new(python)
        .args(["-c", "import numpy, PIL"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

pub fn sanitize_title(title: &str, fallback: &str) -> String {
    let mut out: String = title
        .chars()
        .map(|c| {
            if c.is_ascii_graphic() || c == ' ' {
                c
            } else {
                '_'
            }
        })
        .take(12)
        .collect();
    if out.trim().is_empty() {
        out = fallback
            .chars()
            .map(|c| if c.is_ascii_graphic() || c == ' ' { c } else { '_' })
            .take(12)
            .collect();
    }
    out
}

fn probe_duration(res: &Resources, input: &Path) -> Result<f64, String> {
    if !input.is_file() {
        return Err(format!("input file not found: {}", input.display()));
    }
    let output = res
        .base_command(&res.ffprobe)
        .args([
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
        ])
        .arg(input)
        .output()
        .map_err(|e| format!("failed to run ffprobe: {e}"))?;
    if !output.status.success() {
        let err = String::from_utf8_lossy(&output.stderr);
        return Err(format!("ffprobe failed: {}", err.trim()));
    }
    let text = String::from_utf8_lossy(&output.stdout);
    let dur = text
        .trim()
        .lines()
        .find_map(|l| l.trim().parse::<f64>().ok())
        .ok_or_else(|| format!("could not read video duration from ffprobe output: {:?}", text.trim()))?;
    if !dur.is_finite() || dur <= 0.0 {
        return Err("input video has no positive duration".to_string());
    }
    Ok(dur)
}

pub fn start_job(spec: JobSpec, tx: mpsc::Sender<WorkerMsg>, cancel: Arc<AtomicBool>) {
    thread::spawn(move || {
        let result = run_job(&spec, &tx, &cancel);
        if let Err(err) = result {
            let _ = tx.send(WorkerMsg::Error(err));
        }
    });
}

fn run_job(spec: &JobSpec, tx: &mpsc::Sender<WorkerMsg>, cancel: &Arc<AtomicBool>) -> Result<(), String> {
    let log = |s: String| {
        let _ = tx.send(WorkerMsg::Log(s));
    };
    let res = &spec.resources;
    log(format!("Python: {}", res.python.display()));
    log(format!("Encoder: {}", res.encoder_dir.display()));
    if let Some(t) = &res.template {
        log(format!("Firmware template: {}", t.display()));
    }

    let duration = probe_duration(res, &spec.input)?;
    let max_seg = max_segment_seconds();
    let parts = (((duration - 1e-6) / max_seg).ceil() as usize).max(1);
    log(format!(
        "Input duration {:.1} s ({:.2} min) -> {} ROM{} (max 25 min per ROM)",
        duration,
        duration / 60.0,
        parts,
        if parts == 1 { "" } else { "s" }
    ));
    fs::create_dir_all(&spec.output_dir)
        .map_err(|e| format!("cannot create output folder {}: {e}", spec.output_dir.display()))?;
    let stem = spec
        .input
        .file_stem()
        .map(|s| s.to_string_lossy().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "video".to_string());
    let title = sanitize_title(&spec.title, &stem);
    let jobs = thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(4)
        .saturating_sub(1)
        .clamp(1, 32);

    let stamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    let runtime = env::temp_dir().join(format!("gba-converter-{}-{}", std::process::id(), stamp));
    let runtime_encoder = runtime.join("encoder");
    let runtime_build = runtime.join("build");
    fs::create_dir_all(&runtime_encoder)
        .and_then(|_| fs::create_dir_all(&runtime_build))
        .map_err(|e| format!("cannot create temporary runtime folder: {e}"))?;
    for name in ["encode.py", "mix_gops.py", "vcodec.py", "firmware.py"] {
        let src = res.encoder_dir.join(name);
        fs::copy(&src, runtime_encoder.join(name))
            .map_err(|e| format!("cannot copy {}: {e}", src.display()))?;
    }
    // Optional native CPU fast paths; vcodec.py falls back to pure Python if
    // this library is absent, so development builds work without it.
    let fastlib_name = if cfg!(windows) {
        "fastcodec.dll"
    } else if cfg!(target_os = "macos") {
        "libfastcodec.dylib"
    } else {
        "libfastcodec.so"
    };
    let fastlib = res.encoder_dir.join(fastlib_name);
    if fastlib.is_file() {
        fs::copy(&fastlib, runtime_encoder.join(fastlib_name))
            .map_err(|e| format!("cannot copy {}: {e}", fastlib.display()))?;
    }

    let mut outputs = Vec::new();
    let cleanup_runtime = || {
        let _ = fs::remove_dir_all(&runtime);
    };
    for part_idx in 0..parts {
        if cancel.load(Ordering::Relaxed) {
            cleanup_runtime();
            let _ = tx.send(WorkerMsg::Finished { outputs, cancelled: true });
            return Ok(());
        }
        let part_no = part_idx + 1;
        let start = if parts > 1 {
            Some(part_idx as f64 * max_seg)
        } else {
            None
        };
        let seg_dur = if parts > 1 {
            Some((duration - start.unwrap()).min(max_seg))
        } else {
            None
        };
        let width = parts.to_string().len().max(2);
        let out_name = if parts == 1 {
            format!("{}.gba", stem)
        } else {
            format!("{}_part{:0width$}.gba", stem, part_no, width = width)
        };
        let out_path = spec.output_dir.join(out_name);
        let stats_path = out_path.with_extension("json");
        let work = runtime.join(format!("part{:02}", part_no));
        fs::create_dir_all(&work).map_err(|e| format!("cannot create work folder: {e}"))?;

        let seg_span = format!(
            "Part {}/{} ({:.0} s{}): {}",
            part_no,
            parts,
            seg_dur.unwrap_or(duration),
            start
                .map(|s| format!(" starting at {:.0} s", s))
                .unwrap_or_default(),
            out_path.display()
        );
        log(seg_span);

        let seg_result = if spec.max_quality {
            run_max_quality(
                spec, tx, cancel, &runtime_encoder, &runtime_build, &work,
                &out_path, &stats_path, &title, jobs, start, seg_dur,
                seg_dur.unwrap_or(duration), part_no, parts,
            )
        } else {
            run_fast(
                spec,
                tx,
                cancel,
                &runtime_encoder,
                &runtime_build,
                &work,
                &out_path,
                &stats_path,
                &title,
                jobs,
                start,
                seg_dur,
                part_no,
                parts,
            )
        };
        match seg_result {
            Ok(()) => {}
            Err(RunErr::Cancelled) => {
                let _ = fs::remove_dir_all(&work);
                cleanup_runtime();
                let _ = tx.send(WorkerMsg::Finished {
                    outputs,
                    cancelled: true,
                });
                return Ok(());
            }
            Err(RunErr::Failed(e)) => {
                let _ = fs::remove_dir_all(&work);
                cleanup_runtime();
                return Err(e);
            }
        }
        let _ = fs::remove_dir_all(&work);
        outputs.push(out_path);
    }
    cleanup_runtime();
    let _ = tx.send(WorkerMsg::Finished {
        outputs,
        cancelled: false,
    });
    Ok(())
}

enum RunErr {
    Cancelled,
    Failed(String),
}

#[allow(clippy::too_many_arguments)]
fn run_fast(
    spec: &JobSpec,
    tx: &mpsc::Sender<WorkerMsg>,
    cancel: &Arc<AtomicBool>,
    runtime_encoder: &Path,
    runtime_build: &Path,
    work: &Path,
    out_path: &Path,
    stats_path: &Path,
    title: &str,
    jobs: usize,
    start: Option<f64>,
    duration: Option<f64>,
    part_no: usize,
    parts: usize,
) -> Result<(), RunErr> {
    let res = &spec.resources;
    let mut cmd = res.base_command(&res.python);
    apply_python_env(&mut cmd, res, runtime_build);
    cmd.arg(runtime_encoder.join("encode.py"))
        .arg("-i")
        .arg(&spec.input)
        .arg("-o")
        .arg(out_path)
        .arg("--rom-size")
        .arg("32M")
        .arg("--reserve")
        .arg("32K")
        .arg("--title")
        .arg(title)
        .arg("--frames-per-video")
        .arg("4")
        .arg("--jobs")
        .arg(jobs.to_string())
        .arg("--work")
        .arg(work)
        .arg("--stats")
        .arg(stats_path)
        .arg(if spec.boot_animation { "--boot" } else { "--no-boot" });
    add_template_args(&mut cmd, res);
    if let Some(s) = start {
        cmd.arg("--start").arg(format!("{s:.3}"));
    }
    if let Some(d) = duration {
        cmd.arg("--duration").arg(format!("{d:.3}"));
    }
    run_streaming(cmd, tx, cancel, part_no, parts, 1, 1, "Fast encode")
        .map_err(|e| match e {
            RunErr::Cancelled => RunErr::Cancelled,
            RunErr::Failed(msg) => RunErr::Failed(msg),
        })
}

#[allow(clippy::too_many_arguments)]
fn run_max_quality(
    spec: &JobSpec,
    tx: &mpsc::Sender<WorkerMsg>,
    cancel: &Arc<AtomicBool>,
    runtime_encoder: &Path,
    runtime_build: &Path,
    work: &Path,
    out_path: &Path,
    stats_path: &Path,
    title: &str,
    jobs: usize,
    start: Option<f64>,
    duration: Option<f64>,
    segment_seconds: f64,
    part_no: usize,
    parts: usize,
) -> Result<(), RunErr> {
    let res = &spec.resources;
    let lambdas = lambdas_for_segment(segment_seconds);
    let tags: Vec<String> = lambdas
        .iter()
        .map(|lam| format!("lam{}", *lam as i64))
        .collect();
    let lambda_list = lambdas
        .iter()
        .map(|lam| format!("{}", *lam as i64))
        .collect::<Vec<_>>()
        .join(",");

    if cancel.load(Ordering::Relaxed) {
        return Err(RunErr::Cancelled);
    }
    let mut cmd = res.base_command(&res.python);
    apply_python_env(&mut cmd, res, runtime_build);
    cmd.arg(runtime_encoder.join("encode.py"))
        .arg("-i")
        .arg(&spec.input)
        .arg("-o")
        .arg(work.join("candidate_multi.gba"))
        .arg("--rom-size")
        .arg("32M")
        .arg("--reserve")
        .arg("32K")
        .arg("--title")
        .arg(title)
        .arg("--frames-per-video")
        .arg("4")
        .arg("--lambdas")
        .arg(lambda_list)
        .arg("--multi-dir")
        .arg(work)
        .arg("--jobs")
        .arg(jobs.to_string())
        .arg("--work")
        .arg(work)
        .arg("--palette-cache")
        .arg(work.join("palettes"))
        .arg("--skip-build")
        .arg("--payload-dir")
        .arg(runtime_build)
        .arg(if spec.boot_animation { "--boot" } else { "--no-boot" });
    if let Some(s) = start {
        cmd.arg("--start").arg(format!("{s:.3}"));
    }
    if let Some(d) = duration {
        cmd.arg("--duration").arg(format!("{d:.3}"));
    }
    let stage = format!("Best encode ({} shared lambda candidates)", lambdas.len());
    run_streaming(cmd, tx, cancel, part_no, parts, 1, 1, &stage).map_err(|e| match e {
        RunErr::Cancelled => RunErr::Cancelled,
        RunErr::Failed(msg) => RunErr::Failed(msg),
    })?;
    if cancel.load(Ordering::Relaxed) {
        return Err(RunErr::Cancelled);
    }

    let mut candidates: Vec<(PathBuf, PathBuf)> = Vec::new();
    for tag in &tags {
        let gops_dir = work.join(format!("gops_{}", tag));
        let cand_stats = work.join(format!("{}.json", tag));
        if !cand_stats.is_file() {
            return Err(RunErr::Failed(format!(
                "Best encode did not produce {}",
                cand_stats.display()
            )));
        }
        candidates.push((gops_dir, cand_stats));
    }

    let mut cmd = res.base_command(&res.python);
    apply_python_env(&mut cmd, res, runtime_build);
    cmd.arg(runtime_encoder.join("mix_gops.py"));
    for (dir, stats) in &candidates {
        cmd.arg("--candidate").arg(dir).arg(stats);
    }
    cmd.arg("--audio")
        .arg(runtime_build.join("audio.bin"))
        .arg("-o")
        .arg(out_path)
        .arg("--stats")
        .arg(stats_path)
        .arg("--rom-size")
        .arg("32M")
        .arg("--reserve")
        .arg("32K")
        .arg("--title")
        .arg(title)
        .arg(if spec.boot_animation { "--boot" } else { "--no-boot" });
    add_template_args(&mut cmd, res);
    let _ = tx.send(WorkerMsg::Progress {
        part: part_no,
        parts,
        pass: 1,
        passes: 1,
        stage: "Mixing all lambda passes and building ROM".to_string(),
        fraction: 0.99,
    });
    run_simple(cmd, tx, cancel, "Mix and build").map_err(|e| match e {
        RunErr::Cancelled => RunErr::Cancelled,
        RunErr::Failed(msg) => RunErr::Failed(msg),
    })
}

fn add_template_args(cmd: &mut Command, res: &Resources) {
    if let Some(t) = &res.template {
        cmd.arg("--firmware-template").arg(t);
    } else if let Some(cross) = &res.cross {
        cmd.arg("--cross").arg(cross);
    }
}

fn apply_python_env(cmd: &mut Command, res: &Resources, runtime_build: &Path) {
    let _ = runtime_build;
    cmd.env("OPENBLAS_NUM_THREADS", "1")
        .env("OMP_NUM_THREADS", "1")
        .env("MKL_NUM_THREADS", "1")
        .env("NUMEXPR_NUM_THREADS", "1")
        .env("PYTHONUNBUFFERED", "1")
        .env("PYTHONNOUSERSITE", "1")
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8");
    if let Some(home) = &res.python_home {
        cmd.env("PYTHONHOME", home);
    }
    if let Some(t) = &res.template {
        cmd.env("GBA_FIRMWARE_TEMPLATE", t);
    }
    for rel in [
        "lib/libgsm.so.1",
        "lib/libgsm.dll",
        "lib/gsm.dll",
        "lib/libgsm.dylib",
    ] {
        let libgsm = res.resource_root.join(rel);
        if libgsm.is_file() {
            cmd.env("GBA_LIBGSM", libgsm);
            break;
        }
    }
}

fn run_simple(
    mut cmd: Command,
    tx: &mpsc::Sender<WorkerMsg>,
    cancel: &Arc<AtomicBool>,
    label: &str,
) -> Result<(), RunErr> {
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = cmd
        .spawn()
        .map_err(|e| RunErr::Failed(format!("failed to start {}: {e}", label)))?;
    let stdout = child.stdout.take();
    let stderr = child.stderr.take();
    let tx_out = tx.clone();
    let h_out = stdout.map(|s| {
        thread::spawn(move || {
            for line in BufReader::new(s).lines().map_while(Result::ok) {
                let _ = tx_out.send(WorkerMsg::Log(line));
            }
        })
    });
    let tx_err = tx.clone();
    let h_err = stderr.map(|s| {
        thread::spawn(move || {
            for line in BufReader::new(s).lines().map_while(Result::ok) {
                let _ = tx_err.send(WorkerMsg::Log(line));
            }
        })
    });
    let status = wait_child(&mut child, cancel)?;
    if let Some(h) = h_out {
        let _ = h.join();
    }
    if let Some(h) = h_err {
        let _ = h.join();
    }
    if status.success() {
        Ok(())
    } else {
        Err(RunErr::Failed(format!(
            "{} failed with exit code {:?}",
            label,
            status.code()
        )))
    }
}

#[allow(clippy::too_many_arguments)]
fn run_streaming(
    mut cmd: Command,
    tx: &mpsc::Sender<WorkerMsg>,
    cancel: &Arc<AtomicBool>,
    part: usize,
    parts: usize,
    pass: usize,
    passes: usize,
    label: &str,
) -> Result<(), RunErr> {
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = cmd
        .spawn()
        .map_err(|e| RunErr::Failed(format!("failed to start {}: {e}", label)))?;
    let stdout = child.stdout.take();
    let stderr = child.stderr.take();

    let (line_tx, line_rx) = mpsc::channel::<String>();
    let tx_out = line_tx.clone();
    let h_out = stdout.map(|s| {
        thread::spawn(move || {
            for line in BufReader::new(s).lines().map_while(Result::ok) {
                let _ = tx_out.send(line);
            }
        })
    });
    let tx_err = line_tx.clone();
    let h_err = stderr.map(|s| {
        thread::spawn(move || {
            for line in BufReader::new(s).lines().map_while(Result::ok) {
                let _ = tx_err.send(line);
            }
        })
    });
    drop(line_tx);

    let mut stage = "Starting".to_string();
    let mut stage_frac = 0.0f32;
    let mut normals_frac = 0.0f32;
    loop {
        while let Ok(line) = line_rx.try_recv() {
            parse_progress_line(&line, &mut stage, &mut stage_frac, &mut normals_frac);
            let _ = tx.send(WorkerMsg::Log(line));
        }
        let fraction = (stage_frac + (1.0 - stage_frac) * normals_frac).clamp(0.0, 1.0);
        let _ = tx.send(WorkerMsg::Progress {
            part,
            parts,
            pass,
            passes,
            stage: format!("{}: {}", label, stage),
            fraction,
        });
        if cancel.load(Ordering::Relaxed) {
            let _ = child.kill();
            let _ = child.wait();
            if let Some(h) = h_out {
                let _ = h.join();
            }
            if let Some(h) = h_err {
                let _ = h.join();
            }
            return Err(RunErr::Cancelled);
        }
        if let Ok(Some(status)) = child.try_wait() {
            // Drain any remaining lines.
            thread::sleep(Duration::from_millis(30));
            while let Ok(line) = line_rx.try_recv() {
                parse_progress_line(&line, &mut stage, &mut stage_frac, &mut normals_frac);
                let _ = tx.send(WorkerMsg::Log(line));
            }
            if let Some(h) = h_out {
                let _ = h.join();
            }
            if let Some(h) = h_err {
                let _ = h.join();
            }
            if status.success() {
                let _ = tx.send(WorkerMsg::Progress {
                    part,
                    parts,
                    pass,
                    passes,
                    stage: format!("{}: done", label),
                    fraction: 1.0,
                });
                return Ok(());
            } else {
                return Err(RunErr::Failed(format!(
                    "{} failed with exit code {:?}",
                    label,
                    status.code()
                )));
            }
        }
        thread::sleep(Duration::from_millis(80));
    }
}

fn wait_child(child: &mut Child, cancel: &Arc<AtomicBool>) -> Result<std::process::ExitStatus, RunErr> {
    loop {
        if cancel.load(Ordering::Relaxed) {
            let _ = child.kill();
            let _ = child.wait();
            return Err(RunErr::Cancelled);
        }
        match child.try_wait() {
            Ok(Some(status)) => return Ok(status),
            Ok(None) => thread::sleep(Duration::from_millis(60)),
            Err(e) => return Err(RunErr::Failed(format!("failed to wait for child: {e}"))),
        }
    }
}

fn parse_progress_line(line: &str, stage: &mut String, stage_frac: &mut f32, normals_frac: &mut f32) {
    let t = line.trim();
    if t.starts_with("[1/5]") {
        *stage = t.to_string();
        *stage_frac = 0.02;
        *normals_frac = 0.0;
    } else if t.starts_with("[2/5]") {
        *stage = t.to_string();
        *stage_frac = 0.05;
        *normals_frac = 0.0;
    } else if t.starts_with("[3/5]") {
        *stage = t.to_string();
        *stage_frac = 0.08;
        *normals_frac = 0.0;
    } else if t.starts_with("[4/5]") {
        *stage = t.to_string();
        *stage_frac = 0.28;
        *normals_frac = 0.0;
    } else if t.starts_with("[5/5]") {
        *stage = t.to_string();
        *stage_frac = 0.97;
        *normals_frac = 0.0;
    } else if t.starts_with("mixed ") || t.starts_with("ROM:") {
        *stage = "Finalizing ROM".to_string();
        *stage_frac = 0.99;
        *normals_frac = 0.0;
    }
    let toks: Vec<&str> = t.split_whitespace().collect();
    for i in 0..toks.len().saturating_sub(1) {
        if toks[i + 1] == "normals" && toks[i].contains('/') {
            let mut it = toks[i].split('/');
            if let (Some(a), Some(b)) = (it.next(), it.next()) {
                if let (Ok(done), Ok(total)) = (a.parse::<u64>(), b.parse::<u64>()) {
                    if total > 0 {
                        *normals_frac = (done as f32 / total as f32).clamp(0.0, 1.0);
                    }
                }
            }
        }
    }
    let _ = (stage, stage_frac, normals_frac);
}

// Keep VecDeque imported for consumers that want a bounded log queue.
#[allow(dead_code)]
pub type LogQueue = VecDeque<String>;
