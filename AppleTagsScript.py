import os
import sys
import json
import argparse
import subprocess
import concurrent.futures
import plistlib
import time
import threading # Added for global pause control
from typing import Dict, Optional, List, Tuple, Any

# The extended attribute key used by macOS Finder for file tags (colored labels are included)
TAG_XATTR_KEY = 'com.apple.metadata:_kMDItemUserTags'

# --- NEW: Shared Control Objects ---
class GlobalPauseControl:
    """Manages the global pause state and prompts the user."""
    def __init__(self):
        # Workers check this event: if set, they should wait.
        self.pause_event = threading.Event()
        # Only one worker should handle the prompt at a time.
        self.prompt_lock = threading.Lock()
        
    def signal_pause_and_prompt(self, filepath: str, attempt: int, reason: str) -> bool:
        """
        Sets the pause event, prompts the user for manual resume, 
        and waits for input. Returns True if retry/resume is requested.
        """
        
        # Only prompt if we successfully acquire the lock (first thread to hit error)
        if not self.prompt_lock.acquire(blocking=False):
            # If we didn't get the lock, it means another thread is already prompting.
            # We just wait for the pause to clear.
            self.pause_event.wait()
            return True 

        try:
            # 1. Signal all other threads to pause immediately
            self.pause_event.set()
            
            # 2. Handle the blocking user input in the thread that holds the lock
            print(f"\n--- GLOBAL PAUSE REQUIRED ---", file=sys.stderr)
            print(f"Error for file: {filepath}", file=sys.stderr)
            print(f"Reason: {reason}", file=sys.stderr)
            print(f"Attempt {attempt}. Please resolve the issue (e.g., reconnect VPN) before retrying.", file=sys.stderr)

            while True:
                try:
                    response = input("Do you want to global resume and retry this file? (y/n/c to cancel all): ").strip().lower()
                    if response == 'y':
                        print("Resuming all workers and retrying file...")
                        return True
                    elif response == 'n':
                        print("Skipping this file, resuming other workers...")
                        return False
                    elif response == 'c':
                        # Raise interrupt to cancel the whole program
                        raise KeyboardInterrupt("User cancelled operation during pause.")
                    else:
                        print("Invalid input. Please enter 'y', 'n', or 'c'.", file=sys.stderr)
                except EOFError:
                    print("\nNon-interactive session detected. Skipping file and resuming.", file=sys.stderr)
                    return False
                except KeyboardInterrupt:
                    raise # Propagate up to main loop

        finally:
            # 3. Clear the pause flag and release the lock when done prompting
            self.pause_event.clear()
            self.prompt_lock.release()
            
        return False


def get_tag_data(filepath: str, control: GlobalPauseControl) -> Optional[str]:
    """
    Reads the raw binary data of the Finder tags extended attribute, with user-prompted 
    retry logic for transient I/O errors and timeouts.
    Returns the raw binary output as a hex string, or None if the tag is missing or fails.
    """
    if not os.path.exists(filepath):
        return None

    attempt = 1
    while True: # Loop until success or user skips
        try:
            # Check if another thread has signaled a pause. 
            # If so, wait indefinitely until the event is cleared.
            if control.pause_event.is_set():
                control.pause_event.wait() 

            # The '-x' flag outputs the raw data in hexadecimal format.
            result = subprocess.run(
                ['xattr', '-p', '-x', TAG_XATTR_KEY, filepath],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
                encoding='utf-8'
            )
            
            # --- Success/Not Found ---
            if result.returncode == 0:
                return result.stdout.strip()
            if result.returncode == 1:
                return None
            
            # --- xattr Error (returncode > 1) ---
            if "Operation not permitted" not in result.stderr:
                reason = f"xattr returned error code {result.returncode}: {result.stderr.strip()}"
            else:
                reason = "Operation not permitted (Permission Denied)"
            
        except subprocess.TimeoutExpired:
            reason = "Subprocess timed out (10s)"
        except Exception as e:
            reason = f"Unexpected Python error: {e}"
        except KeyboardInterrupt:
            raise # Let the main thread catch this

        # If error, prompt the user via the global controller.
        if not control.signal_pause_and_prompt(filepath, attempt, reason):
            return None # User chose to skip

        attempt += 1

def get_human_readable_tags(hex_data: Optional[str]) -> str:
    """
    Converts raw hexadecimal tag data (binary PList) into a comma-separated 
    string of human-readable tag names, correctly identifying color-only tags.
    """
    if not hex_data:
        return "None"
    
    # Clean the hex data before parsing by removing all whitespace
    clean_hex_data = "".join(hex_data.split())
    
    try:
        # 1. Convert hex string to bytes
        binary_data = bytes.fromhex(clean_hex_data)
        
        # 2. Parse the binary PList data
        tag_list = plistlib.loads(binary_data)
        
        if not isinstance(tag_list, list):
            return "Parse Error (Not List)"
        
        # 3. Extract tag names and strip the color index suffix (e.g., b'Tag Name\n3')
        human_tags = []
        for tag_data in tag_list:
            tag_str = None

            if isinstance(tag_data, bytes):
                # If it's bytes, decode it
                try:
                    tag_str = tag_data.decode('utf-8')
                except UnicodeDecodeError:
                    human_tags.append("(Undecodable Tag)")
                    continue
            elif isinstance(tag_data, str):
                # If it's already a string, use it directly (fixes the user's issue)
                tag_str = tag_data
            else:
                human_tags.append(f"[Non-Text Item: {type(tag_data).__name__}]")
                continue
            
            if tag_str is not None:
                try:
                    # Split at the newline and take the first part (the name)
                    tag_name = tag_str.split('\n')[0].strip()
                    
                    if tag_name:
                        human_tags.append(tag_name)
                    else:
                        # Identify color-only tags (where the name part is empty)
                        human_tags.append("[Color-Only Tag]") 
                except Exception as e:
                    human_tags.append(f"(Extraction Error: {type(e).__name__})")
        
        # If tag_list was present but we couldn't extract names, give a descriptive error
        if tag_list and not human_tags:
            return "Tags Present (0 Names Extracted)"

        return ", ".join(human_tags) if human_tags else "None"

    except ValueError:
        return "Parse Error (Bad Hex)"
    except Exception as e:
        # Catch errors from plistlib (e.g., Invalid property list format)
        return f"Parse Error ({type(e).__name__})"

def apply_tag_data_internal(filepath: str, hex_data: str, current_hex_data: Optional[str]) -> Tuple[str, Optional[str]]:
    """
    INTERNAL: Actually writes the hex data back to the file system (ADD/OVERWRITE).
    This is only called when live_run is True and a change is required.
    
    Returns a tuple: (status: str, old_tags: Optional[str])
    """
    action = 'OVERWROTE' if current_hex_data else 'RESTORED'
    
    try:
        # The '-x' flag makes xattr interpret the input as hex data.
        result = subprocess.run(
            ['xattr', '-w', '-x', TAG_XATTR_KEY, hex_data, filepath],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            encoding='utf-8'
        )

        if result.returncode == 0:
            return action, current_hex_data
        else:
            if "Operation not permitted" not in result.stderr:
                print(f"Error writing tags for {filepath}: {result.stderr.strip()}", file=sys.stderr)
            return 'ERROR_WRITE', current_hex_data

    except Exception as e:
        print(f"Unexpected error writing tags for {filepath}: {e}", file=sys.stderr)
        return 'ERROR_WRITE', current_hex_data

def remove_tag_data_internal(filepath: str) -> str:
    """
    Internal function to remove the tag extended attribute from a file.
    This is only called when live_run is True and a removal is required.
    Returns a status string ('REMOVED', 'SKIPPED_NO_TAGS', 'ERROR_REMOVE').
    """
    try:
        # The '-d' flag deletes the specified attribute
        result = subprocess.run(
            ['xattr', '-d', TAG_XATTR_KEY, filepath],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            encoding='utf-8'
        )

        # Returns 0 on success, 1 if attribute was not found (which means it's removed)
        if result.returncode == 0:
            return 'REMOVED'
        elif result.returncode == 1:
             return 'SKIPPED_NO_TAGS' # Should be caught by caller, but safe
        else:
            if "Operation not permitted" not in result.stderr:
                print(f"Error removing tags for {filepath}: {result.stderr.strip()}", file=sys.stderr)
            return 'ERROR_REMOVE'

    except Exception as e:
        print(f"Unexpected error removing tags for {filepath}: {e}", file=sys.stderr)
        return 'ERROR_REMOVE'

def restore_worker(path: str, hex_data: str, live_run: bool, control: GlobalPauseControl) -> Tuple[str, Optional[str], Optional[str]]:
    """
    Worker function executed by the thread pool during restore. 
    Handles dry-run/live-run logic and calls internal execution functions.
    
    Returns: (status: str, old_tags_hex: Optional[str], new_tags_hex: Optional[str])
    """
    # 1. Get current tags (always needed to determine action)
    # Note: get_tag_data now handles retries and pauses user if connection drops
    current_hex_data = get_tag_data(path, control) 
    
    if not os.path.exists(path):
        return 'SKIPPED_NOT_FOUND', None, hex_data
        
    # 2. Check for NO_CHANGE
    if current_hex_data == hex_data:
        return 'NO_CHANGE', current_hex_data, hex_data
        
    # --- State change required. Determine intended action ---
    
    if hex_data:
        # Intended action: Add or Overwrite
        action_base = 'OVERWROTE' if current_hex_data else 'RESTORED'
    else: 
        # Intended action: Remove tags
        action_base = 'REMOVED'
        
    if not live_run:
        # Dry Run Mode: Return the intended action without executing
        return f'DRY_RUN_{action_base}', current_hex_data, hex_data
    else:
        # Live Run Mode: Execute the change
        if hex_data:
            # Case A: ADD/CHANGE tags
            status, old_hex = apply_tag_data_internal(path, hex_data, current_hex_data)
            return status, old_hex, hex_data
        else:
            # Case B: REMOVE tags
            remove_status = remove_tag_data_internal(path)
            return remove_status, current_hex_data, hex_data


def backup_tags(root_path: str, db_path: str, max_workers: int, control: GlobalPauseControl):
    """
    Traverses the filesystem and saves tag data to a JSON file.
    Uses a ThreadPoolExecutor for concurrent file processing.
    """
    start_time = time.time() # Start timing
    root_path = os.path.abspath(root_path)
    print(f"Starting tag backup in '{root_path}' using {max_workers} threads...")
    
    # Stores {relative_path: hex_tag_data}
    tag_database: Dict[str, str] = {}
    
    # A list of paths to be processed by the thread pool
    all_files: List[str] = []

    # --- Step 1: Collect all files to process ---
    print("Indexing files...")
    for dirpath, dirnames, filenames in os.walk(root_path):
        # Exclude directories that start with '.' or other common system directories
        dirnames[:] = [d for d in dirnames if not d.startswith(('.', '@')) and d not in ['Library', 'node_modules', '.git']]
        for filename in filenames:
            if not filename.startswith(('.', '@')):
                full_path = os.path.join(dirpath, filename)
                all_files.append(full_path)
    
    total_files = len(all_files)
    processed_count = 0
    tags_found_count = 0

    print(f"Found {total_files} files to check. Processing in parallel...")
    
    # --- Step 2: Process files in parallel ---
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        # Map the get_tag_data function to all file paths
        # Use a lambda to pass the control object to the worker
        future_to_file = {executor.submit(get_tag_data, filepath, control): filepath for filepath in all_files}

        for future in concurrent.futures.as_completed(future_to_file):
            filepath = future_to_file[future]
            processed_count += 1
            
            try:
                hex_data = future.result()
                if hex_data:
                    # Save the tags using a relative path
                    relative_path = os.path.relpath(filepath, root_path)
                    tag_database[relative_path] = hex_data
                    tags_found_count += 1
                
            except Exception as exc:
                print(f'{filepath} generated an exception: {exc}', file=sys.stderr)

            # Print status update every 1000 files
            if processed_count % 1000 == 0 or processed_count == total_files:
                print(f"Progress: {processed_count}/{total_files} files processed. Tags found: {tags_found_count}", end='\r')
                
    print("\nFile processing complete. Saving database...")

    # --- Step 3: Save the database ---
    try:
        with open(db_path, 'w') as f:
            json.dump(tag_database, f, indent=4)
        print(f"✅ Success! Tags for {tags_found_count} files saved to '{db_path}'.")
    except Exception as e:
        print(f"CRITICAL ERROR: Could not save database to '{db_path}': {e}", file=sys.stderr)

    end_time = time.time()
    duration = end_time - start_time
    print(f"Time taken: {duration:.2f} seconds")


def restore_tags(root_path: str, db_path: str, max_workers: int, log_file_path: Optional[str], verbose: bool, live_run: bool, control: GlobalPauseControl):
    """
    Loads tag data from a JSON file and applies them to the filesystem, 
    performing change checks and logging.
    """
    start_time = time.time() # Start timing
    root_path = os.path.abspath(root_path)
    print(f"Starting tag restore in '{root_path}' using {max_workers} threads...")

    # --- Step 1: Load the database ---
    try:
        with open(db_path, 'r') as f:
            tag_database: Dict[str, str] = json.load(f)
    except FileNotFoundError:
        print(f"CRITICAL ERROR: Database file not found at '{db_path}'. Cannot restore.", file=sys.stderr)
        return
    except json.JSONDecodeError:
        print(f"CRITICAL ERROR: Failed to decode JSON from '{db_path}'. Is the file corrupted?", file=sys.stderr)
        return
        
    total_entries = len(tag_database)
    print(f"Loaded database with {total_entries} files to restore tags for.")
    
    # --- Live Run / Dry Run Pre-check and Countdown ---
    if live_run:
        print("\n*** LIVE RUN MODE: Changes WILL be applied to the filesystem. ***")
        print("Starting 3 second countdown. Press Ctrl+C to cancel.")
        for i in range(3, 0, -1):
            print(f"Executing in {i}...", end='\r')
            try:
                time.sleep(1)
            except KeyboardInterrupt:
                print("\nRestore cancelled by user.")
                return
        print("Executing now.                                   ")
    else:
        print("\n*** DRY RUN MODE: No changes will be made to the filesystem. ***")
        print("Use the --live flag to apply changes.")
    
    # Prepare work list: (full_path, hex_data)
    work_list: List[Tuple[str, str]] = []
    for relative_path, hex_data in tag_database.items():
        full_path = os.path.join(root_path, relative_path)
        work_list.append((full_path, hex_data))

    processed_count = 0
    restored_count = 0
    
    # --- Logging Setup ---
    log_file = None
    if log_file_path:
        try:
            log_file = open(log_file_path, 'w')
            log_file.write(f"--- Tag Restoration Log for {root_path} ---\n")
            # UPDATED HEADER: Includes both Old and New Tag Names, moves FULL Hex to end.
            log_file.write("Status         | Old Tag Names                | New Tag Names                | File Path                                 | Old Tag Data (Hex) (FULL)\n") 
            log_file.write("-----------------|------------------------------|------------------------------|-------------------------------------------|--------------------------\n")
        except IOError as e:
            print(f"Warning: Could not open log file at '{log_file_path}'. Logging to file skipped. Error: {e}", file=sys.stderr)
            log_file = None

    def log_action(action: str, path: str, old_tags_hex: Optional[str], new_tags_hex: Optional[str]):
        """Helper function to log action to terminal and file."""
        
        # 1. Generate human-readable tags
        old_tags_human = get_human_readable_tags(old_tags_hex)
        new_tags_human = get_human_readable_tags(new_tags_hex) # Derive new tags
        
        # 2. Terminal Message (EXCLUDES HEX)
        terminal_log_message = (
            # FIX: Increased status field width from 15 to 20 for alignment
            f"[{action:<20}] " 
            f"Old: {old_tags_human:<25} | "
            f"New: {new_tags_human:<25} | "
            f"Path: {path}"
        )
        
        # 3. File Message (INCLUDES FULL HEX AT THE END, SINGLE-LINE)
        if old_tags_hex:
            # Remove ALL whitespace (spaces and newlines) from the hex string
            clean_hex = "".join(old_tags_hex.split())
        else:
            clean_hex = 'None'

        file_log_message = (
            f"{action:<15} | "
            f"{old_tags_human:<28} | " 
            f"{new_tags_human:<28} | " # New column for new human-readable tags
            f"{path:<43} | " 
            f"{clean_hex}" # Cleaned, single-line hex data
        )
        
        # Shorter message for the standard status bar / non-verbose logging
        message = f"[{action:<15}] {path}" 

        if verbose:
            if action in ['OVERWROTE', 'REMOVED', 'RESTORED', 'NO_CHANGE'] or action.startswith('DRY_RUN'): 
                # Print the custom message that EXCLUDES HEX
                print(terminal_log_message)
            else:
                # Use the shorter message for less important statuses if verbose
                print(message)
        
        if log_file:
            log_file.write(file_log_message + '\n')

    # --- Step 2: Restore files in parallel ---
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        # Submit tasks to the thread pool, passing the live_run and control object
        future_to_item = {
            executor.submit(restore_worker, path, hex_data, live_run, control): (path, hex_data) 
            for path, hex_data in work_list
        }

        for future in concurrent.futures.as_completed(future_to_item):
            path, new_tags_hex = future_to_item[future] # Extract the target hex (new tags)
            processed_count += 1
            
            try:
                # restore_worker returns a status tuple (action, old_tags_hex, new_tags_hex)
                action, old_tags_hex, _ = future.result() 
                # Pass all values to log_action
                log_action(action, path, old_tags_hex, new_tags_hex)
                
                # Only count successful tag sets or removals (non-dry-run actions)
                if action in ['RESTORED', 'OVERWROTE', 'REMOVED']:
                    restored_count += 1
                    
            except Exception as exc:
                error_msg = f'{path} generated a general exception during restore: {exc}'
                print(error_msg, file=sys.stderr)
                log_action('ERROR_GENERAL', path, None, new_tags_hex)
            
            # Print status update every 1000 files
            if processed_count % 1000 == 0 or processed_count == total_entries:
                print(f"Progress: {processed_count}/{total_entries} files processed. Actions taken: {restored_count}", end='\r')

    print("\nRestore processing complete.")
    
    # --- Logging Cleanup ---
    if log_file:
        log_file.write(f"-----------------|------------------------------|------------------------------|-------------------------------------------|--------------------------\n")
        log_file.write(f"--- Completed. {restored_count} successful actions recorded. ---")
        log_file.close()
        print(f"Log saved to '{log_file_path}'.")

    # Final Summary based on mode
    if live_run:
        print(f"✅ Success! Live actions (applied/removed) for {restored_count} out of {total_entries} database entries.")
    else:
        # Dry-run count should just be the total number of items processed
        dry_run_count = total_entries - work_list.count(('SKIPPED_NOT_FOUND', '')) # Simple estimate
        print(f"✅ Success! Dry-run complete. {dry_run_count} intended actions logged.")
    
    end_time = time.time()
    duration = end_time - start_time
    print(f"Time taken: {duration:.2f} seconds")


def main():
    """
    Parses command-line arguments and executes the requested operation (backup or restore).
    """
    parser = argparse.ArgumentParser(
        description="macOS Finder Tag Backup and Restore Utility (using xattr and parallel processing)."
    )
    
    parser.add_argument(
        '--root',
        type=str,
        required=True,
        help="The root directory to start traversing (e.g., /Users/yourname/Documents)."
    )
    parser.add_argument(
        '--db',
        type=str,
        required=True,
        help="Path to the JSON database file to save to (backup) or load from (restore)."
    )
    parser.add_argument(
        '--workers',
        type=int,
        default=os.cpu_count() * 2 if os.cpu_count() else 8,
        help=f"Number of worker threads to use for parallel processing (default: {os.cpu_count() * 2 if os.cpu_count() else 8})."
    )
    
    # New arguments for logging during restore
    parser.add_argument(
        '--log-file',
        type=str,
        default=None,
        help="Optional path to a file where restoration actions will be logged."
    )
    parser.add_argument(
        '--verbose',
        action='store_true',
        help="Print restoration actions to the terminal in real-time."
    )
    
    # New argument for live run
    parser.add_argument(
        '--live',
        action='store_true',
        help="Execute changes (restore/overwrite/remove tags). By default, restore runs in dry-run mode."
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        '--backup',
        action='store_true',
        help="Run the backup operation: read tags and save to the database file."
    )
    group.add_argument(
        '--restore',
        action='store_true',
        help="Run the restore operation: read tags from the database file and apply to files."
    )

    args = parser.parse_args()
    
    # Ensure workers is at least 1
    max_workers = max(1, args.workers)
    
    # Initialize the global pause controller
    control = GlobalPauseControl()

    if args.backup:
        backup_tags(args.root, args.db, max_workers, control)
    elif args.restore:
        # Pass the new logging and live arguments and control object to restore_tags
        restore_tags(args.root, args.db, max_workers, args.log_file, args.verbose, args.live, control)
    else:
        # Should not happen due to mutually_exclusive_group(required=True)
        parser.print_help()


if __name__ == '__main__':
    # Check if we are running on macOS, as 'xattr' is system-specific
    if sys.platform != 'darwin':
        print("Error: This script is designed for macOS only due to its reliance on the 'xattr' utility and specific tag attributes.", file=sys.stderr)
        sys.exit(1)
        
    try:
        main()
    except KeyboardInterrupt as e:
        print(f"\nOperation aborted: {e}")
        sys.exit(1)