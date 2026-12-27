"""
Maintenance tasks: cleanup and metrics.
"""

import os
import time
import shutil
import logging

import tasks as _pkg


def _get_disk_usage_percent(path='/app/data'):
    """Get disk usage percentage for the given path."""
    usage = _pkg.storage.disk_usage()
    if usage is None:
        return 0.0  # S3 or other backends without disk limits
    try:
        total, used, free = usage
        return (used / total) * 100
    except Exception as e:
        logging.error(f"Error getting disk usage: {e}")
        return 0.0


def _get_directory_size(path):
    """Get total size of a directory in bytes."""
    total_size = 0
    try:
        for dirpath, dirnames, filenames in os.walk(path):
            for filename in filenames:
                filepath = os.path.join(dirpath, filename)
                if os.path.exists(filepath):
                    total_size += os.path.getsize(filepath)
    except Exception as e:
        logging.error(f"Error calculating directory size for {path}: {e}")
    return total_size


# How long a failed capture can be retried. Matches FAILED_JOB_TTL in tasks/capture.py.
CAPTURE_FAILURE_RETENTION = 3600

# How long a finished capture is kept: until downloaded, and after. Longer than for other
# jobs, as a book takes hours to capture again. Its metadata must outlive this, or cleanup
# takes the files for orphans; see tasks/capture.py.
CAPTURE_RETENTION = 24 * 3600
CAPTURE_DOWNLOADED_RETENTION = 3600

# How long a failed batched conversion is kept, so that Retry can resume it.
RESUME_RETENTION = 24 * 3600

# How long a deleted job's links explain that it expired. web/routes/conversion.py reads this.
EXPIRED_NOTICE_TTL = 30 * 24 * 3600


def _job_retention_decision(
    job_id, meta, now, upload_dir, output_dir,
    retention_failure, retention_downloaded, retention_no_download, retention_orphan,
    emergency_cleanup
):
    """Decide whether a job should be deleted and return (should_delete, reason, priority)."""
    should_delete = False
    reason = ""
    priority = 0

    if meta:
        status = meta.get('status')
        completed_at = float(meta['completed_at']) if meta.get('completed_at') else None
        created_at = float(meta['created_at']) if meta.get('created_at') else None
        downloaded_at = float(meta['downloaded_at']) if meta.get('downloaded_at') else None
        last_viewed = float(meta['last_viewed']) if meta.get('last_viewed') else None
        started_at = float(meta['started_at']) if meta.get('started_at') else None

        if status == 'FAILURE':
            # Use completed_at if available, fall back to created_at for
            # jobs that failed before the worker could set completed_at
            ref = completed_at or created_at
            if meta.get('from') == 'capture':
                # Finishing the session again retries from these files, and re-capturing
                # a book is far more work than re-uploading a document.
                retention_failure = max(retention_failure, CAPTURE_FAILURE_RETENTION)
            if meta.get('resumable') == 'true':
                retention_failure = max(retention_failure, RESUME_RETENTION)
            if ref and now > ref + retention_failure:
                should_delete, reason, priority = True, "Failed job expired (5m)", 10
        elif status == 'SUCCESS':
            if meta.get('from') == 'capture':
                retention_downloaded = max(retention_downloaded, CAPTURE_DOWNLOADED_RETENTION)
                retention_no_download = max(retention_no_download, CAPTURE_RETENTION)
            reference_time = last_viewed or downloaded_at or completed_at
            if downloaded_at or last_viewed:
                if now > reference_time + retention_downloaded:
                    should_delete, reason, priority = True, f"Downloaded/viewed job expired ({retention_downloaded // 60}m since last access)", 5
            elif completed_at and now > completed_at + retention_no_download:
                should_delete, reason, priority = True, f"Completed job (not downloaded) expired ({retention_no_download // 3600}h)", 3

        # A long PDF is converted in batches, each of which reports when it finished.
        active_at = float(meta.get('last_batch_at') or 0) or started_at
        if not completed_at and active_at and now > active_at + 7200:
            should_delete, reason, priority = True, "Stale processing job (2h)", 8
        elif status == 'PENDING' and created_at and now > created_at + 7200:
            should_delete, reason, priority = True, "Stale PENDING job (2h)", 8
    else:
        check_path = os.path.join(upload_dir, job_id)
        if not os.path.exists(check_path):
            check_path = os.path.join(output_dir, job_id)
        if os.path.exists(check_path):
            mtime = os.path.getmtime(check_path)
            if now > mtime + retention_orphan:
                should_delete, reason, priority = True, "Orphaned job expired (1h fallback)", 7

    if emergency_cleanup:
        should_delete = True
        priority = 15
        reason = f"EMERGENCY: {reason}" if reason else "EMERGENCY: Disk >95% full"

    return should_delete, reason, priority


@_pkg.celery.task(name='tasks.cleanup_old_files')
def cleanup_old_files():
    """Performs intelligent cleanup of old job files based on retention policies."""
    RETENTION_SUCCESS_NO_DOWNLOAD = 3600
    RETENTION_SUCCESS_DOWNLOADED = 600
    RETENTION_FAILURE = 300
    RETENTION_ORPHAN = 3600

    upload_dir = getattr(_pkg.storage, 'upload_folder', os.environ.get('UPLOAD_FOLDER', 'data/uploads'))
    output_dir = getattr(_pkg.storage, 'output_folder', os.environ.get('OUTPUT_FOLDER', 'data/outputs'))

    # Primary source: Redis sorted set (Story 4.3 — no filesystem fallback)
    # Run tasks.migrate_filesystem_jobs once after upgrade to register pre-existing jobs.
    job_ids = set(_pkg.redis_client.zrangebyscore('jobs:active', '-inf', '+inf'))

    disk_usage_percent = _pkg._get_disk_usage_percent(upload_dir)
    emergency_cleanup = disk_usage_percent > 95

    if emergency_cleanup:
        logging.warning(f"EMERGENCY CLEANUP: Disk usage at {disk_usage_percent:.1f}%")
    elif disk_usage_percent > 80:
        logging.info(f"Aggressive cleanup: Disk usage at {disk_usage_percent:.1f}%")

    logging.info(f"Running cleanup. Found {len(job_ids)} jobs on disk.")

    now = time.time()
    deletion_candidates = []

    for job_id in job_ids:
        if not _pkg.is_valid_uuid(job_id):
            continue

        meta = _pkg.get_job_metadata(job_id)
        should_delete, reason, priority = _pkg._job_retention_decision(
            job_id, meta, now, upload_dir, output_dir,
            RETENTION_FAILURE, RETENTION_SUCCESS_DOWNLOADED,
            RETENTION_SUCCESS_NO_DOWNLOAD, RETENTION_ORPHAN,
            emergency_cleanup
        )

        if should_delete:
            upload_path = os.path.join(upload_dir, job_id)
            output_path = os.path.join(output_dir, job_id)
            total_size = (
                (_pkg._get_directory_size(upload_path) if os.path.exists(upload_path) else 0) +
                (_pkg._get_directory_size(output_path) if os.path.exists(output_path) else 0)
            )
            deletion_candidates.append({
                'job_id': job_id, 'reason': reason,
                'priority': priority, 'size_bytes': total_size,
                'key': f"job:{job_id}"
            })

    deletion_candidates.sort(key=lambda x: (x['priority'], x['size_bytes']), reverse=True)
    logging.info(f"Found {len(deletion_candidates)} jobs eligible for deletion")

    total_freed = 0
    for candidate in deletion_candidates:
        job_id = candidate['job_id']
        size_mb = candidate['size_bytes'] / (1024 * 1024)
        logging.info(f"Deleting job {job_id} ({size_mb:.2f} MB). Reason: {candidate['reason']}")

        try:
            _pkg.storage.delete_job(job_id)
            total_freed += candidate['size_bytes']
            _pkg.redis_client.set(f"expired:{job_id}", '1', ex=EXPIRED_NOTICE_TTL)
        except Exception as e:
            logging.error(f"Error deleting job {job_id}: {e}")

        _pkg.redis_client.delete(candidate['key'])
        _pkg.redis_client.zrem('jobs:active', job_id)

    logging.info(f"Cleanup complete. Freed {total_freed / (1024 * 1024):.2f} MB")

    try:
        for key in _pkg.redis_client.scan_iter("capture:session:*"):
            if _pkg.redis_client.ttl(key) == -1:
                _pkg.redis_client.delete(key)
                logging.info(f"Deleted orphaned capture session key: {key}")
    except Exception as e:
        logging.warning(f"Error cleaning up capture session keys: {e}")


@_pkg.celery.task(name='tasks.sweep_orphaned_temp_files')
def sweep_orphaned_temp_files():
    """Story 3.3 backstop: remove S3StorageBackend local-staging directories
    left behind by a hard-killed worker (finally blocks never ran).

    No-op for LocalStorageBackend — cleanup_local_stage() there is a no-op
    too, since local backend's "local path" is the real file, not a stage.
    sweep_orphaned_local_stage() only ever deletes inside the backend's own
    temp root (see S3StorageBackend._stage_path_for's containment check).
    """
    ORPHAN_STAGE_MAX_AGE = 3600  # 1h — generous vs. the longest task time_limit (1800s)

    sweep = getattr(_pkg.storage, 'sweep_orphaned_local_stage', None)
    if sweep is None:
        return 0

    removed = sweep(ORPHAN_STAGE_MAX_AGE)
    if removed:
        logging.info(f"Orphan sweep: removed {removed} stale local-stage director(y/ies)")
    return removed


@_pkg.celery.task(name='tasks.migrate_filesystem_jobs')
def migrate_filesystem_jobs():
    """One-time migration: register filesystem jobs into Redis sorted set.

    Story 4.3 criterion 3: Scans upload/output dirs, zadd's any job IDs
    not already tracked. Safe to run multiple times (zadd with nx=True).
    Invoke once after upgrade: celery call tasks.migrate_filesystem_jobs
    """
    from storage import LocalStorageBackend
    if not isinstance(_pkg.storage, LocalStorageBackend):
        logging.info("Migration: skipped — not using local storage backend")
        return 0

    upload_dir = _pkg.storage.upload_folder
    output_dir = _pkg.storage.output_folder

    fs_job_ids = set()
    for d in [upload_dir, output_dir]:
        if os.path.exists(d):
            fs_job_ids.update(
                entry for entry in os.listdir(d)
                if _pkg.is_valid_uuid(entry)
            )

    already_tracked = set(
        _pkg.redis_client.zrangebyscore('jobs:active', '-inf', '+inf')
    )
    untracked = fs_job_ids - already_tracked

    if untracked:
        now = time.time()
        mapping = {job_id: now for job_id in untracked}
        _pkg.redis_client.zadd('jobs:active', mapping, nx=True)
        logging.warning(
            f"Migration: registered {len(untracked)} untracked filesystem "
            f"jobs into jobs:active"
        )
    else:
        logging.info("Migration: no untracked filesystem jobs found")

    return len(untracked)


@_pkg.celery.task(name='tasks.update_metrics')
def update_metrics():
    """Periodic task to update queue metrics and cache worker status."""
    try:
        from metrics import update_queue_metrics
        update_queue_metrics(_pkg.redis_client)
    except Exception as e:
        logging.error(f"Error updating queue metrics: {e}")

    try:
        from metrics import update_redis_pool_metrics
        update_redis_pool_metrics(_pkg.redis_client)
    except Exception as e:
        logging.error(f"Error updating Redis pool metrics: {e}")

    # Cache worker availability in Redis for fast health-check reads
    try:
        inspect = _pkg.celery.control.inspect(timeout=3)
        active_workers = inspect.active()
        worker_count = len(active_workers) if active_workers else 0
        _pkg.redis_client.hset('workers:status', mapping={
            'worker_count': str(worker_count),
            'status': 'up' if worker_count > 0 else 'down',
            'updated_at': str(time.time()),
        })
    except Exception as e:
        logging.error(f"Error caching worker status: {e}")
        _pkg.redis_client.hset('workers:status', mapping={
            'status': 'unknown',
            'updated_at': str(time.time()),
            'error': str(e),
        })
