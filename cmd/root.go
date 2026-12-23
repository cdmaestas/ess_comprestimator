package cmd

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log"
	"math/rand/v2"
	"os"
	"path/filepath"
	"runtime"
	"sync"
	"time"

	"github.com/minio/minlz"
	wr "github.com/mroth/weightedrand"
	"github.com/spf13/cobra"
)

// rootCmd represents the base command when called without any subcommands
var rootCmd = &cobra.Command{
	Use:   "ess_comprestimator",
	Short: "Estimates compression ratios for IBM Storage Scale Systems with FCM4 drives",
	Long: `   IBM ESS Comprestimator analyzes files in a directory and estimates
    the compression ratio that would be achieved using FCM4 drives on an ESS system.

    It works by sampling files proportionally to their size and compressing the samples
    using a similar compression algorithm to FCMs, providing an accurate estimate of space savings.`,
	Run: func(cmd *cobra.Command, args []string) {
		runComprestimator(cmd)
	},
}

// Execute adds all child commands to the root command and sets flags appropriately.
// This is called by main.main(). It only needs to happen once to the rootCmd.
func Execute() {
	err := rootCmd.Execute()
	if err != nil {
		os.Exit(1)
	}
}

func init() {
	rootCmd.Version = VERSION

	// Path
	rootCmd.Flags().StringP("path", "p", "", "Path to run ess_comprestimator on")
	if err := rootCmd.MarkFlagRequired("path"); err != nil {
		panic(err) // programming error: flag name mismatch
	}

	rootCmd.Flags().StringP("error-log", "l", "comprestimator_errors.log", "Log file path for errors (files that couldn't be read or compressed)")

	// Sampling flags
	rootCmd.Flags().Int16("sampling-percentage", 10, "What percentage of data should be sampled")
	rootCmd.Flags().Bool("exhaustive-sample", false, "Sample entire directory (slow, but maximal accuracy)")
	rootCmd.MarkFlagsMutuallyExclusive("sampling-percentage", "exhaustive-sample")

	// Performance flags
	rootCmd.Flags().Int("threads", max(1, runtime.GOMAXPROCS(0)), "How many threads to use for processing. Uses # of logical CPUs by default")

	// Exclusion flags
	rootCmd.Flags().StringSlice("exclude", []string{}, "Glob patterns to exclude files/directories (can be specified multiple times)")
	rootCmd.Flags().Bool("exclude-hidden", false, "Exclude hidden files and directories (those starting with '.')")

}

type fileInfo struct {
	path  string
	size  int64
	count int64
	// sequential reads blocks [firstBlock, firstBlock+count) in order
	// (exhaustive mode); otherwise count blocks are read at random offsets.
	sequential bool
	firstBlock int64
}

type compressResult struct {
	preCompress      int64
	postCompress     int64
	samplesProcessed int64
	skippedBytes     int64
	// unreadable is set when a file failed to open or read during sampling
	unreadable *fileInfo
	// totals, filled in once all results are accumulated
	unreadableFiles int64
	unreadableBytes int64
}

type scanResult struct {
	files     []fileInfo
	totalSize int64
	errors    int64 // entries that could not be read while scanning
	excluded  int64 // left out on request, or not a regular file
}

const VERSION = "2.1.0"

// Compression level used for sampling. LevelBalanced is deliberate:
// minlz's fast levels (LevelSuperFast, LevelFastest) fall back to a pure-Go
// encoder on non-amd64 builds that returns "incompressible" for ALL input
// (minlz v1.1.1–v1.2.0), which made every sample misclassify and the tool
// report "No data was compressed successfully" on Apple Silicon. Balanced
// uses a working encoder on every architecture and keeps estimates
// consistent across platforms. Verified by TestMinlzTryEncodeCompressibleText.
const COMPRESSION_LEVEL = minlz.LevelBalanced

const SAMPLE_LEN = 16384
const DEFAULT_SAMPLES_PER_BUFFER = 16384
const DEFAULT_SAMPLE_RATIO = .1
const BLOCKS_PER_JOB = 1024 // splits large files across workers in exhaustive mode
const PROGRESS_UPDATE_INTERVAL = 100_000
const FCM4_MAX_COMPRESSION_RATIO = 4.0

// Given a number of bytes, return a string converting them to a human readable
// format (e.g. 1024124 -> 1.02 MB)
func prettyBytes(sizeInBytes int64) string {
	units := [6]string{"bytes", "KB", "MB", "GB", "TB", "PB"}
	size := float64(sizeInBytes)
	for _, unit := range units {
		if size < 1024 || unit == "PB" {
			return fmt.Sprintf("%.2f %v", size, unit)
		}
		size /= 1024
	}
	panic("unreachable")
}

// Given a root path, recursively walk the path and list the files to sample,
// along with their total size
func scanFiles(root string, errorLogger *log.Logger, excludePatterns []string, excludeHidden bool) (scanResult, error) {
	var files []fileInfo
	var totalSize int64

	var filesProcessed int64
	var filesSkipped int64 // could not be read
	var excluded int64     // left out on request

	// A --path that is itself a symlink is followed; links below it are not
	root, err := filepath.EvalSymlinks(root)
	if err != nil {
		return scanResult{}, fmt.Errorf("resolving path: %w", err)
	}

	err = filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			filesSkipped++
			if errorLogger != nil {
				errorLogger.Printf("Failed to read during scan: %s: %v", path, err)
			}
			return nil
		}

		isRoot := path == root // exclusions apply to the contents only

		// Check if hidden file/directory should be excluded
		if !isRoot && excludeHidden && len(d.Name()) > 1 && d.Name()[0] == '.' {
			excluded++
			if errorLogger != nil {
				errorLogger.Printf("Skipping: %s/%s", path, d.Name())
			}
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}

		// Check if path matches any exclude patterns
		for _, pattern := range excludePatterns {
			matched, err := filepath.Match(pattern, d.Name())
			if !isRoot && err == nil && matched {
				excluded++
				if errorLogger != nil {
					errorLogger.Printf("Skipping: %s", d.Name())
				}
				if d.IsDir() {
					return filepath.SkipDir
				}
				return nil
			}
		}

		if d.IsDir() {
			return nil
		}

		// Symlinks, pipes, sockets and devices hold no data of their own here
		if !d.Type().IsRegular() {
			excluded++
			if errorLogger != nil {
				errorLogger.Printf("Skipping non-regular file: %s", path)
			}
			return nil
		}

		info, err := d.Info()
		if err != nil {
			filesSkipped++
			if errorLogger != nil {
				errorLogger.Printf("Failed to get file info: %s: %v", path, err)
			}
			return nil
		}

		size := info.Size()
		totalSize += size
		filesProcessed++
		files = append(files, fileInfo{path: path, size: size})

		if filesProcessed%PROGRESS_UPDATE_INTERVAL == 0 {
			fmt.Printf("\r%-80s\rMapping directory | %v found so far (%v files were not read)", "", prettyBytes(totalSize), filesSkipped)
		}
		return nil
	})
	fmt.Printf("\r%-80s\rMapping directory | %v found so far (%v files were not read)", "", prettyBytes(totalSize), filesSkipped)

	if excluded > 0 {
		fmt.Printf("\n%d entries excluded (by option, or not a regular file)", excluded)
	}
	if filesSkipped > 0 {
		filesSkippedRatio := float64(filesSkipped) / float64(filesProcessed+filesSkipped)
		fmt.Printf("\nNote: %d of %d files (%.2f%%) could not be read and are excluded from the estimate. See error log for details.\n",
			filesSkipped, filesProcessed+filesSkipped, filesSkippedRatio*100)
	}
	if err != nil {
		return scanResult{}, fmt.Errorf("walking the path %q: %w", root, err)
	}

	if totalSize == 0 {
		return scanResult{}, fmt.Errorf("nothing to sample: no data found under %q", root)
	}
	return scanResult{files, totalSize, filesSkipped, excluded}, nil
}

// newSampler builds a weighted random sampler, enabling files to be sampled
// with weighted preference based on their size
func newSampler(files []fileInfo) (*wr.Chooser, error) {
	population := make([]wr.Choice, len(files))
	for i, f := range files {
		population[i] = wr.NewChoice(f, uint(f.size))
	}
	return wr.NewChooser(population...)
}

// Given a file_info object, take file_info.read_count random samples from
// the file (of size SAMPLE_LEN) and compress them, returning the pre and post
// compressed sizes
func compressSample(sample fileInfo) (int64, int64, int64, int64, error) {
	file, err := os.Open(sample.path)
	if err != nil {
		return 0, 0, 0, 0, err
	}
	defer file.Close()

	var pre int64
	var post int64
	var skipped int64
	buffer := make([]byte, SAMPLE_LEN)
	for i := range sample.count {
		var offset int64
		if sample.sequential {
			offset = (sample.firstBlock + i) * SAMPLE_LEN
		} else if sample.size > SAMPLE_LEN {
			offset = rand.Int64N(sample.size - SAMPLE_LEN)
		}

		// ReadAt fills the buffer unless the file ends first
		n, err := file.ReadAt(buffer, offset)
		if err != nil && (!errors.Is(err, io.EOF) || n == 0) {
			return 0, 0, 0, 0, err
		}

		// TryEncode returns nil for incompressible data (e.g. already-compressed
		// or encrypted files). Track those bytes separately so we can report
		// how much of the sampled data was skipped.
		compressed := minlz.TryEncode(nil, buffer[:n], COMPRESSION_LEVEL)
		if compressed == nil {
			skipped += int64(n)
			continue
		}
		pre += int64(n)
		post += int64(len(compressed))
	}

	return pre, post, sample.count, skipped, nil
}

// Compressor thread entrypoint. Takes a compression job from jobs, compresses
// it, and sends off the results to intermediate_results channel where they can
// be accumulated
func compressorWorker(jobs <-chan fileInfo, intermediateResults chan<- compressResult, errorLogger *log.Logger) {
	for {
		job, more := <-jobs
		if !more {
			return
		}
		pre, post, samplesProcessed, skipped, err := compressSample(job)
		if err != nil {
			if errorLogger != nil {
				errorLogger.Printf("Failed to compress: %s: %v", job.path, err)
			}
			intermediateResults <- compressResult{unreadable: &job}
			continue
		}
		intermediateResults <- compressResult{
			preCompress: pre, postCompress: post,
			samplesProcessed: samplesProcessed, skippedBytes: skipped,
		}
	}
}

// Given intermediate (partial) compression results, accumulate them into a
// running average compression ratio
func accumulateResults(intermediateResults <-chan compressResult, finalResult chan<- compressResult, sampleCount int64) {
	var totalPre int64
	var totalPost int64
	var totalSamples int64
	var totalSkipped int64
	unreadable := map[string]int64{} // by path: a large file spans several jobs
	startTime := time.Now().UnixMilli()
	for {
		result, more := <-intermediateResults
		if !more {
			total := compressResult{
				preCompress: totalPre, postCompress: totalPost,
				samplesProcessed: totalSamples, skippedBytes: totalSkipped,
				unreadableFiles: int64(len(unreadable)),
			}
			for _, size := range unreadable {
				total.unreadableBytes += size
			}
			finalResult <- total
			return
		}

		if result.unreadable != nil {
			unreadable[result.unreadable.path] = result.unreadable.size
			continue
		}

		totalPre += result.preCompress
		totalPost += result.postCompress
		totalSamples += result.samplesProcessed
		totalSkipped += result.skippedBytes

		nowTime := time.Now().UnixMilli()

		ratio := fullSampleRatio(totalPre, totalPost, totalSkipped)

		fmt.Printf("\r%-80s\rRatio: %.3fx | Progress %.2f%% (%v/s)",
			"",    // Clear the line first
			ratio, // Rolling Compression Ratio
			100*float64(totalSamples)/float64(sampleCount),                          // Percent Progress
			prettyBytes(int64(float64(totalPre)/(float64(nowTime-startTime)/1000))), // Units /s
		)
	}
}

// Configuration holds the runtime configuration from CLI flags
type config struct {
	path               string
	errorLog           string
	samplingPercentage int16
	exhaustiveSample   bool
	threads            int
	excludePatterns    []string
	excludeHidden      bool
}

// parseFlags extracts and validates CLI flags.
// Flag-getter errors only occur on a name/type mismatch (a programming
// error), so they are asserted rather than silently discarded.
func parseFlags(cmd *cobra.Command) (*config, error) {
	must := func(err error) {
		if err != nil {
			panic(err) // programming error: flag name or type mismatch
		}
	}

	path, err := cmd.Flags().GetString("path")
	must(err)

	errorLog, err := cmd.Flags().GetString("error-log")
	must(err)
	samplingPercentage, err := cmd.Flags().GetInt16("sampling-percentage")
	must(err)
	if samplingPercentage < 1 {
		return nil, errors.New("ERROR: Sampling percentage must be greater than 0")
	}
	if samplingPercentage > 100 {
		return nil, errors.New("ERROR: Sampling percentage must be less than 100")
	}

	exhaustiveSample, err := cmd.Flags().GetBool("exhaustive-sample")
	must(err)
	threads, err := cmd.Flags().GetInt("threads")
	must(err)
	if threads < 1 {
		return nil, errors.New("ERROR: Thread count must be at least 1")
	}
	excludePatterns, err := cmd.Flags().GetStringSlice("exclude")
	must(err)
	excludeHidden, err := cmd.Flags().GetBool("exclude-hidden")
	must(err)

	return &config{
		path:               path,
		errorLog:           errorLog,
		samplingPercentage: samplingPercentage,
		exhaustiveSample:   exhaustiveSample,
		threads:            threads,
		excludePatterns:    excludePatterns,
		excludeHidden:      excludeHidden,
	}, nil
}

// calculateSampleCount determines how many samples to take based on configuration
func calculateSampleCount(totalSize int64, cfg *config) int64 {
	partitionCount := totalSize / SAMPLE_LEN
	sampleRatio := float64(cfg.samplingPercentage) / 100.0
	n := int64(float64(partitionCount) * sampleRatio)
	if totalSize > 0 {
		return max(n, 1) // small data sets must not round down to nothing
	}
	return n
}

// blockCount is the number of blocks in a file, counting a short last block
func blockCount(size int64) int64 {
	return (size + SAMPLE_LEN - 1) / SAMPLE_LEN
}

// submitExhaustiveJobs queues every block of every file exactly once
func submitExhaustiveJobs(files []fileInfo, jobs chan<- fileInfo) {
	for _, f := range files {
		blocks := blockCount(f.size)
		for first := int64(0); first < blocks; first += BLOCKS_PER_JOB {
			jobs <- fileInfo{
				path: f.path, size: f.size, sequential: true,
				firstBlock: first, count: min(BLOCKS_PER_JOB, blocks-first),
			}
		}
	}
}

// submitCompressionJobs generates and submits compression work to the job channel
func submitCompressionJobs(sampler *wr.Chooser, sampleCount int64, jobs chan<- fileInfo) {
	samplesPerBuffer := int64(DEFAULT_SAMPLES_PER_BUFFER)
	bufferCount := (sampleCount / samplesPerBuffer) + 1

	for i := range bufferCount {
		if i == bufferCount-1 {
			samplesPerBuffer = sampleCount % samplesPerBuffer
		}

		buffer := make(map[string]fileInfo)
		for range samplesPerBuffer {
			sample := sampler.Pick().(fileInfo)
			currentValue := buffer[sample.path].count
			buffer[sample.path] = fileInfo{path: sample.path, size: sample.size, count: currentValue + 1}
		}

		for _, val := range buffer {
			jobs <- val
		}
	}
}

// fullSampleRatio is the ratio to provision from: incompressible data takes
// up its full size, so it counts 1:1 on both sides
func fullSampleRatio(pre, post, skipped int64) float64 {
	if post+skipped == 0 {
		return 0
	}
	return float64(pre+skipped) / float64(post+skipped)
}

// displayResults prints the final compression results
func displayResults(res compressResult, scan scanResult) {
	if res.preCompress+res.skippedBytes == 0 {
		fmt.Printf("\n\nError: No data could be sampled (%d files could not be read)\n", res.unreadableFiles)
		os.Exit(1)
	}

	ratio := fullSampleRatio(res.preCompress, res.postCompress, res.skippedBytes)
	sampled := res.preCompress + res.skippedBytes
	compressible := "n/a"
	if res.postCompress > 0 {
		compressible = fmt.Sprintf("%.3fx", float64(res.preCompress)/float64(res.postCompress))
	}

	// backend/models/results.py parses these lines; tests/test_end_to_end.py
	// fails if the two drift apart
	fmt.Println("\n\n-- Comprestimator Results ---------------")
	fmt.Printf("Estimated Compression Ratio (full sample): %.3fx\n", ratio)
	fmt.Printf("Compression Ratio (compressible data only): %v\n", compressible)
	fmt.Printf("Pre-compression size: %v\nPost-compression size: %v\n",
		prettyBytes(sampled), prettyBytes(res.postCompress+res.skippedBytes))
	fmt.Printf("Incompressible: %v (%.1f%%)\n",
		prettyBytes(res.skippedBytes), 100*float64(res.skippedBytes)/float64(sampled))
	fmt.Printf("Samples: %d\n", res.samplesProcessed)
	fmt.Printf("Unreadable files: %d (%v)\nUnreadable entries during scan: %d\nExcluded entries: %d\n\n",
		res.unreadableFiles, prettyBytes(res.unreadableBytes), scan.errors, scan.excluded)

	if res.unreadableFiles > 0 {
		fmt.Printf("Note: %d files (%v) could not be read during sampling and are not in the estimate. See error log for details.\n",
			res.unreadableFiles, prettyBytes(res.unreadableBytes))
	}

	if ratio > FCM4_MAX_COMPRESSION_RATIO {
		fmt.Println("Note: FCM4 drives are limited to 4x physical space. Use a compression ratio of 4x when provisioning vdisksets")
	}
}

// Comprestimator tool entry point
func runComprestimator(cmd *cobra.Command) {
	fmt.Println("-- IBM ESS Comprestimator v" + VERSION + " --------")

	cfg, err := parseFlags(cmd)
	if err != nil {
		fmt.Println(err)
		os.Exit(1)
	}

	// Set up error logging
	var errorLogger *log.Logger
	var errorFile *os.File
	if cfg.errorLog != "" {
		errorFile, err = os.Create(cfg.errorLog)
		if err != nil {
			fmt.Printf("Warning: Could not create error log file: %v\n", err)
		} else {
			defer errorFile.Close()
			errorLogger = log.New(errorFile, "", log.LstdFlags)
		}
	}

	scan, err := scanFiles(cfg.path, errorLogger, cfg.excludePatterns, cfg.excludeHidden)
	if err != nil {
		fmt.Println(err)
		os.Exit(1)
	}

	fmt.Println()
	jobs := make(chan fileInfo, 1)
	intermediateResults := make(chan compressResult, 1)

	var compressorsGroup sync.WaitGroup
	for range cfg.threads {
		compressorsGroup.Go(func() {
			compressorWorker(jobs, intermediateResults, errorLogger)
		})
	}

	var sampleCount int64
	var sampler *wr.Chooser
	if cfg.exhaustiveSample {
		for _, f := range scan.files {
			sampleCount += blockCount(f.size)
		}
	} else {
		sampleCount = calculateSampleCount(scan.totalSize, cfg)
		if sampler, err = newSampler(scan.files); err != nil {
			fmt.Println(err)
			os.Exit(1)
		}
	}
	finalResult := make(chan compressResult, 1)
	go accumulateResults(intermediateResults, finalResult, sampleCount)

	if cfg.exhaustiveSample {
		submitExhaustiveJobs(scan.files, jobs)
	} else {
		submitCompressionJobs(sampler, sampleCount, jobs)
	}
	close(jobs)

	compressorsGroup.Wait()
	close(intermediateResults)

	res := <-finalResult
	displayResults(res, scan)
}
