use std::{error::Error, io, path::PathBuf};
use vmm_dom0::image::{build_plain, file_sha256};

fn main() -> Result<(), Box<dyn Error>> {
    let mut args = std::env::args_os().skip(1);
    let (Some(archive), Some(digest), Some(output), None) =
        (args.next(), args.next(), args.next(), args.next())
    else {
        return Err(io::Error::other("Usage: oci-to-erofs ARCHIVE MANIFEST_HEX OUTPUT").into());
    };
    let output = PathBuf::from(output);
    let parent = output
        .parent()
        .filter(|path| output.is_absolute() && path.is_dir())
        .ok_or_else(|| {
            io::Error::other("Expected an absolute output path in a staging directory")
        })?;
    let mut manifest = [0; 32];
    hex::decode_to_slice(digest.as_encoded_bytes(), &mut manifest)?;
    let mut built = build_plain(&PathBuf::from(archive), manifest, parent)?;
    let sha256 = hex::encode(file_sha256(built.file.as_file_mut())?);
    let metadata = serde_json::to_string(&serde_json::json!({
        "physical_bytes": built.file.as_file().metadata()?.len(),
        "sha256": sha256,
        "defaults": built.defaults,
    }))?;
    built.file.as_file().sync_all()?;
    built.file.persist_noclobber(output)?;
    println!("{metadata}");
    Ok(())
}
