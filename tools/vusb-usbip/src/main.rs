#[cfg(windows)]
mod device;
#[cfg(windows)]
mod windows;
#[cfg(windows)]
mod wire;

#[cfg(windows)]
fn main() -> std::process::ExitCode {
    use std::process::ExitCode;
    const USAGE: &str = "usage: vusb-usbip tcp:PORT [--host HOST] [--port PORT]";
    let mut host = String::from("127.0.0.1");
    let mut port = 3240;
    let mut chardev = None;
    let mut help = false;
    let mut args = std::env::args().skip(1);
    let parse = (|| -> Result<(), String> {
        while let Some(arg) = args.next() {
            let (flag, value) = arg.split_once('=').map_or((arg.as_str(), None), |(k, v)| (k, Some(v)));
            let mut value = || value.map(str::to_owned).or_else(|| args.next()).ok_or_else(|| format!("{flag} requires a value"));
            match flag {
                "-h" | "--help" => {
                    help = true;
                    return Ok(());
                }
                "--host" => host = value()?,
                "--port" => port = value()?.parse().map_err(|_| "invalid --port".to_owned())?,
                _ if !arg.starts_with('-') && chardev.is_none() => chardev = Some(arg),
                _ => return Err(format!("unrecognized argument: {arg}")),
            }
        }
        if chardev.is_none() { return Err("chardev is required".to_owned()); }
        Ok(())
    })();
    if let Err(e) = parse {
        eprintln!("{USAGE}\n{e}");
        return ExitCode::from(2);
    }
    if help {
        println!("{USAGE}");
    } else if let Err(e) = windows::run(&chardev.unwrap(), host, port) {
        eprintln!("USB/IP exporter: {e}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}

#[cfg(not(windows))]
fn main() {
    eprintln!("Use tools/vusb-usbip.py on this platform");
    std::process::exit(2);
}
