from Settings import getSettings
import mutagen
import re
import logging
import tempfile
from pathlib import Path
import os
import shutil
import Util
from Util import getAudioFiles, runFfmpeg, getAudioCodec, FFMPEG_PROGRESS_ARGS, ALWAYS_TRANSCODE_TYPES
import Reporter
import Safety

log = logging.getLogger(__name__)
settings = None

def loadSettings():
    global settings
    settings = getSettings()

def findTitleNum(title, whichNum) -> int:
    title = title.upper()
    try:
        return int(re.findall(r'\d+', title)[whichNum])  #find all numbers, return specified
    except IndexError:
        if any(word in title for word in ["intro".upper(), "prologue".upper()]):
            log.debug("Intro or prologue detected. Setting as first element in trackmap.")
            return 0
        if any(word in title for word in ["outro".upper(), "epilogue".upper(), "credits".upper()]):
            log.debug("Outro, epilogue, or credits detected. Setting as last element in trackmap.")
            return 999
        else:
            log.debug("Failed to find keyword or number in title on numberPosition " + str(whichNum))
            return -1   #no more numbers in title


def orderByTrackNumber(tracks, hasMultipleDisks):
    log.debug("Attempting to order files by track number...")
    chapters = [None] * (len(tracks) + 1)


    if hasMultipleDisks:
        tracksDone = 0
        disk = 1
        while tracksDone < len(tracks):
            if disk > len(tracks):
                #disc numbering has gaps or is inconsistent; nothing left to place
                log.debug("Unable to resolve disc numbering. Aborting track number sort.")
                return []
            offset = tracksDone
            for track in tracks:
                try:
                    diskNumber = int(track['discnumber'][0].split('/')[0])
                    trackNumber = int(track['tracknumber'][0].split('/')[0])
                except (KeyError, ValueError, IndexError):
                    log.debug("Missing or malformed disc/track number. Aborting track number sort.")
                    return []

                if diskNumber == disk:
                    index = trackNumber + offset
                    if index < 0 or index >= len(chapters) or chapters[index] is not None:
                        log.debug("Invalid or overlapping track numbers detected. Aborting track number sort.")
                        return []
                    chapters[index] = track
                    tracksDone += 1
            disk += 1
    else:
        for track in tracks:
            trackNumber = int(track['tracknumber'][0].split('/')[0])
            if trackNumber < 0 or trackNumber >= len(chapters):
                log.debug("Track number out of range. Aborting track number sort.")
                return []
            if chapters[trackNumber] == None:
                chapters[trackNumber] = track
            else:
                log.debug("Overlapping track numbers detected. Aborting track number sort.")
                return []

    if chapters[0] == None:
        chapters = chapters[1:]

    if chapters[-1] == None:
        chapters = chapters[:-1]

    if any(chapter is None for chapter in chapters):
        #gaps mean numbering didn't line up (e.g. discs not numbered from 1)
        log.debug("Gaps in track numbering detected. Aborting track number sort.")
        return []

    return chapters


def orderByTitle(tracks, folderPath=None):
    log.debug("Attempting to order files by name...")
    whichNum = 0

    #TODO fails to detect janky disk number formatting in lean mean thirteen
    while True:
        trackMap = {}
        for track in tracks:
            key = findTitleNum(Path(track.filename).stem, whichNum)
            if key in trackMap and key != -1:
                log.debug("Duplicate track numbers detected at position " + str(whichNum))
                trackMap = {999:"error"}
                break
            else:
                trackMap[key] = track
        ordered = sorted(trackMap.keys())

        if -1 in trackMap:
            log.debug("Failed to order files by name")
            return []   #no more numbers, no order beginning in 1
        elif ordered[0] != 0 and ordered[0] != 1:
            whichNum += 1
            continue
        else:
            tracksOut = []
            for key in ordered:
                tracksOut.append(trackMap[key])
            return tracksOut
    

class MergePlanError(Exception):
    """A chapter folder that cannot be merged. The message is the reason shown to the user."""


class MergeJob:
    #pickled to ProcessPoolExecutor workers, so hold only simple values
    def __init__(self, folderPath, files, concatPath, chapPath, finalPath, transcode, move, search):
        self.folderPath = Path(folderPath)
        self.files = [str(f) for f in files]  #the chapters, in book order
        self.concatPath = str(concatPath)
        self.chapPath = str(chapPath)
        self.finalPath = str(finalPath)       #the merged file, in this run's temp folder
        self.transcode = transcode
        self.move = move
        self.search = search                  #what to look the book up by, known before any merging
        self.chapters = len(self.files)


#the first group with any files wins, so a folder is only ever merged as one kind of audio
_CHAPTER_GROUPS = (('.mp3', '.mp4'), ('.m4a', '.m4b'), ('.flac',), ('.opus',), ('.ogg', '.oga'), ('.wav',), ('.wma',))


def chapterFiles(folderPath):
    """The audio files of one chapter folder that make up its book (see _CHAPTER_GROUPS)."""
    candidates = getAudioFiles(Path(folderPath))
    for suffixes in _CHAPTER_GROUPS:
        files = [f for f in candidates if f.suffix.lower() in suffixes]
        if files:
            return files
    return []


def findChapterFolders(root, batch, tempRoot):
    """Folders under root that hold audio, deepest first, at most batch of them. The root itself and the
    temp folder are never books."""
    root, tempRoot = Path(root), Path(tempRoot)
    found = []

    def walk(folder):
        for sub in sorted(p for p in folder.iterdir() if p.is_dir() and p != tempRoot):
            if len(found) >= batch:
                return
            walk(sub)
        if folder != root and len(found) < batch and chapterFiles(folder):
            found.append(folder)

    walk(root)
    return found


def searchTextFor(folderPath, track):
    """What to search for a chapter folder before it is merged: the chapters' album and author tags when
    they have them (chapter *titles* are no use), else the folder name."""
    album = ""
    author = ""
    try:
        if Util.canReadTags(track):
            values = track.get('album') or []
            album = str(values[0]).strip() if values else ""
            author = Util.getAuthor(track)
    except Exception:
        log.debug("Could not read search hints from chapter tags", exc_info=True)

    if album and author:
        return f"{album} - {author}"
    return album or Path(folderPath).name


def runMergeJob(job, settings=None):
    """The ffmpeg half of a merge. Runs in a pool worker and touches no book-status state.

    Writes a hidden partial beside the merged file's name, checks it against the chapters' combined
    length, and renames it into place; returns True on success."""
    Reporter.bookStep(Reporter.STEP_MERGE, job.folderPath.name,
                      f"{job.chapters} chapter{'s' if job.chapters != 1 else ''}")
    log.debug("Begin combining")

    final = Path(job.finalPath)
    partial = Safety.partialFor(final)
    partial.unlink(missing_ok=True)

    # Chapters in these formats are merged directly to M4B/AAC: stream-copy via concat doesn't
    # update FLAC's internal sample numbers, causing non-monotonic DTS, and none of them can sit in
    # an MP4 container as-is anyway. Transcoding in one pass avoids a broken intermediate file and a
    # redundant decode/encode cycle.
    codecArgs = ['-c:a', 'aac', '-q:a', '3'] if job.transcode else ['-codec', 'copy']
    cmd = ['ffmpeg',
           '-nostdin',  #never prompt on stdin (a prompt would hang the run)
           '-y',        #the target is this job's own partial
           '-f', 'concat',
           '-safe', '0',
           '-i', job.concatPath,
           '-i', job.chapPath, "-map_metadata", "1",
           *codecArgs,
           '-vn',   #disable video
           '-hide_banner',  #suppress version/build info header
           '-loglevel', 'error']
    if Util.ffmpegThreads > 0:
        cmd += ['-threads', str(Util.ffmpegThreads)]
    cmd += [*FFMPEG_PROGRESS_ARGS, 'file:' + str(partial)]

    #TODO manually parse out ffmpeg warnings like "Error reading comment frame, skipped", "Incorrect BOM value", "Application provided invalid, non monotonically increasing dts to muxer in <stream 0: 182540921472 >= 182539260288>"

    lengths = [Safety.probeDuration(f) for f in job.files]
    expected = sum(lengths) if all(length is not None for length in lengths) else -1

    try:
        if not runFfmpeg(cmd, Reporter.STEP_MERGE, job.folderPath.name, expected):
            partial.unlink(missing_ok=True)
            return False
        if not Safety.verifyOutput(partial, expected):
            log.error(f"Merged output for {job.folderPath.name} did not verify (missing, empty or the wrong length)")
            partial.unlink(missing_ok=True)
            return False
        Safety.commit(partial, final)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return True


def cleanupMerge(job, removeChapters):
    """Remove a merge's working files. removeChapters=True also removes the chapter files themselves: only
    ever after the book's final output exists, because until then they are the book's only complete copy."""
    paths = [job.concatPath, job.chapPath, job.finalPath]
    if removeChapters:
        paths += job.files
    for path in paths:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            log.debug("Could not remove %s", path, exc_info=True)


def prepareMerge(folderPath, workDir, number):
    """Order a folder's chapters and write the lists ffmpeg needs, without merging anything or touching
    the chapter files. Returns (MergeJob, firstTrack); raises MergePlanError for a folder that can't be
    merged. firstTrack is the first chapter as mutagen opened it, for seeding the metadata search."""
    folderPath = Path(folderPath)
    log.debug("Planning merge of chapters in " + folderPath.name)
    files = chapterFiles(folderPath)
    if not files:
        raise MergePlanError("No audio files found")

    needsTranscode = files[0].suffix.lower() in ALWAYS_TRANSCODE_TYPES
    outSuffix = '.m4b' if needsTranscode else files[0].suffix.lower()
    log.debug(str(len(files)) + " chapters detected")
    #the merged file is only an intermediate in the temp folder; --rename is applied when Processing places it in the output
    #TODO improve processing for multiple disks not in metadata

    pieces = orderFiles(files)   #raises MergePlanError when the order can't be worked out
    concatPath, chapPath = createTempFiles(pieces, workDir)
    finalPath = Path(workDir) / f"book-{number:03d}{outSuffix}"
    first = pieces[0]
    job = MergeJob(folderPath, [p.filename for p in pieces], concatPath, chapPath, finalPath,
                   needsTranscode, settings.move, searchTextFor(folderPath, first))
    return job, first


def orderFiles(files):
    pieces = []
    tracks = []
    hasMultipleDisks = False

    for file in files:
        try:
            track = mutagen.File(file, easy=True)
        except Exception:
            raise MergePlanError("Corrupt or unreadable audio file") from None
        if track is None:
            raise MergePlanError("Corrupt or unreadable audio file")

        tracks.append(track)

        try:
            #easy tags are strings, possibly "disc/total" format
            if int(track['discnumber'][0].split('/')[0]) > 1:
                hasMultipleDisks = True
        except (KeyError, ValueError, IndexError):
            pass

    try:
        pieces = orderByTrackNumber(tracks, hasMultipleDisks)
    except Exception as e:
        log.debug("Failed to order files by track number")
        pass

    if len(pieces) == 0:
        pieces = orderByTitle(tracks)

    if len(pieces) == 0:
        raise MergePlanError("Failed to order files")

    log.debug("Pieces ordered")
    return pieces


def createTempFiles(pieces, workDir):
    log.debug("Write files to tempConcatFileList")
    with tempfile.NamedTemporaryFile(delete=False, mode='w', suffix='.txt', dir=workDir) as tempConcatFile, \
    tempfile.NamedTemporaryFile(delete=False, mode='w', suffix='.txt', dir=workDir) as tempChapFile:
        runningTime = 0
        chapCount = 1
        tempChapFile.write(";FFMETADATA1\n")

        for p in pieces: #p = mutagen easyMP*
            #the concat list's quoting: a single quote inside a quoted name is written '\'' (close, escaped quote, reopen).
            #That is all that is needed to refer to a chapter by its real name, so the chapters are never renamed.
            path = str(Path(p.filename).resolve()).replace("'", "'\\''")
            tempConcatFile.write(f"file '{path}'\n")

            tempChapFile.write("[CHAPTER]\n")
            tempChapFile.write("TIMEBASE=1/1000\n")
            tempChapFile.write(f"START={runningTime}\n")
            runningTime += p.info.length * 1000
            tempChapFile.write(f"END={runningTime}\n")
            tempChapFile.write(f"title=Chapter {chapCount}\n\n")
            chapCount += 1

        return tempConcatFile.name, tempChapFile.name
