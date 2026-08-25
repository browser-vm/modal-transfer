import os
import shutil
import uuid
import hashlib
from typing import Optional

from fastapi import FastAPI, File, UploadFile, HTTPException, Form, Depends
from fastapi.responses import FileResponse, JSONResponse
import modal

# Initialize the Modal App
app = modal.App("easy-file-transfer")

# Initialize a Modal Volume to store the uploaded files persistently
# Volume provides a network file system accessible by our Modal functions
volume = modal.Volume.from_name("file-transfer-volume", create_if_missing=True)

# Define the mount path inside the Modal container where the volume will be accessible
VOLUME_MOUNT_PATH = "/data"

# Define the FastAPI application
web_app = FastAPI(
    title="Easy File Transfer API",
    description="A simple API for transferring files securely via Modal.",
    version="1.0.0"
)

def get_file_path(file_id: str) -> str:
    """Returns the full path to a file given its ID."""
    return os.path.join(VOLUME_MOUNT_PATH, file_id)

def get_meta_path(file_id: str) -> str:
    """Returns the full path to the metadata file (storing password hash and original name)."""
    return os.path.join(VOLUME_MOUNT_PATH, f"{file_id}.meta")

def hash_password(password: str) -> str:
    """Hashes a password using SHA-256 for secure storage."""
    return hashlib.sha256(password.encode()).hexdigest()

def verify_password(stored_hash: str, provided_password: str) -> bool:
    """Verifies a provided password against a stored hash."""
    return stored_hash == hash_password(provided_password)

@web_app.post("/upload")
async def upload_file(
    file: UploadFile = File(...),
    password: Optional[str] = Form(None)
):
    """
    Uploads a file to the Modal Volume.
    Generates a unique file ID and optionally stores a hashed password for later deletion.
    """
    try:
        # Generate a unique UUID for the file
        file_id = str(uuid.uuid4())
        file_path = get_file_path(file_id)
        meta_path = get_meta_path(file_id)

        # Save the uploaded file to the Volume
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        # Prepare metadata (original filename and optionally password hash)
        meta_content = f"{file.filename}\n"
        if password:
            meta_content += f"{hash_password(password)}\n"
        
        # Save metadata to a companion file
        with open(meta_path, "w") as meta_file:
            meta_file.write(meta_content)
            
        # Ensure the volume is synced so changes are persisted immediately
        volume.commit()

        return JSONResponse(
            status_code=200,
            content={
                "message": "File uploaded successfully",
                "file_id": file_id,
                "filename": file.filename,
                "has_password": password is not None
            }
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Upload failed: {str(e)}")

@web_app.get("/download/{file_id}")
async def download_file(file_id: str):
    """
    Downloads a file by its ID.
    Retrieves the original filename from the metadata to set the Content-Disposition correctly.
    """
    # Refresh volume to ensure we see the latest files
    volume.reload()
    
    file_path = get_file_path(file_id)
    meta_path = get_meta_path(file_id)

    # Check if the file and metadata exist
    if not os.path.exists(file_path) or not os.path.exists(meta_path):
        raise HTTPException(status_code=404, detail="File not found")

    # Read the original filename from the metadata file
    try:
        with open(meta_path, "r") as meta_file:
            # First line is always the original filename
            original_filename = meta_file.readline().strip()
    except Exception as e:
        # Fallback if metadata is corrupted
        original_filename = f"downloaded_file_{file_id}"

    # Return the file as a response, preserving the original filename
    return FileResponse(
        path=file_path, 
        filename=original_filename,
        media_type='application/octet-stream'
    )

@web_app.delete("/delete/{file_id}")
async def delete_file(file_id: str, password: str = Form(...)):
    """
    Deletes a file by its ID, requiring the correct password set during upload.
    """
    # Refresh volume to get latest state
    volume.reload()
    
    file_path = get_file_path(file_id)
    meta_path = get_meta_path(file_id)

    # Verify existence
    if not os.path.exists(file_path) or not os.path.exists(meta_path):
        raise HTTPException(status_code=404, detail="File not found")

    # Read metadata to check password
    stored_hash = None
    try:
        with open(meta_path, "r") as meta_file:
            lines = meta_file.readlines()
            if len(lines) > 1:
                # Second line (if exists) is the password hash
                stored_hash = lines[1].strip()
    except Exception as e:
         raise HTTPException(status_code=500, detail="Could not read file metadata.")

    # Check if a password was set for this file
    if not stored_hash:
        raise HTTPException(status_code=403, detail="File cannot be deleted (no password was set during upload)")

    # Verify the provided password
    if not verify_password(stored_hash, password):
        raise HTTPException(status_code=401, detail="Incorrect password")

    # If verification passes, delete both the file and its metadata
    try:
        os.remove(file_path)
        os.remove(meta_path)
        # Commit the deletion to the volume
        volume.commit()
        return {"message": "File deleted successfully"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete file: {str(e)}")


@app.function(
    # Use an image that includes FastAPI and Uvicorn
    image=modal.Image.debian_slim().pip_install("fastapi", "uvicorn", "python-multipart"),
    # Mount the volume we created earlier
    volumes={VOLUME_MOUNT_PATH: volume},
    # Ensure the function stays awake if expected to handle frequent requests (optional)
    # keep_warm=1 
)
@modal.asgi_app()
def fastapi_app():
    """
    Entry point for the Modal app.
    It returns the FastAPI application instance to be served by Modal.
    """
    return web_app