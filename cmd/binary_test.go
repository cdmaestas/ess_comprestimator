package cmd

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

var buildOnce = sync.OnceValues(func() (string, error) {
	dir, err := os.MkdirTemp("", "ce-test-")
	if err != nil {
		return "", err
	}
	bin := filepath.Join(dir, "ess_comprestimator")
	out, err := exec.Command("go", "build", "-o", bin, "..").CombinedOutput()
	if err != nil {
		return "", fmt.Errorf("go build: %v\n%s", err, out)
	}
	return bin, nil
})

// runTool runs the real binary and returns its combined output and exit code.
func runTool(t *testing.T, args ...string) (string, int) {
	t.Helper()
	bin, err := buildOnce()
	if err != nil {
		t.Fatal(err)
	}
	args = append(args, "--error-log", filepath.Join(t.TempDir(), "errors.log"))
	out, err := exec.Command(bin, args...).CombinedOutput()
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		return string(out), exit.ExitCode()
	}
	if err != nil {
		t.Fatal(err)
	}
	return string(out), 0
}

func writeFile(t *testing.T, path string, data []byte) {
	t.Helper()
	if err := os.WriteFile(path, data, 0o644); err != nil {
		t.Fatal(err)
	}
}

func text(n int) []byte {
	return bytes.Repeat([]byte("compressible line of text\n"), n/26+1)[:n]
}

// --exhaustive-sample must read every block of every file exactly once, so the
// sampled size is the data size, to the byte.
func TestExhaustiveReadsEveryBlockOnce(t *testing.T) {
	dir := t.TempDir()
	total := int64(20*SAMPLE_LEN + 5000)
	writeFile(t, filepath.Join(dir, "big"), text(20*SAMPLE_LEN+5000))
	for i := range 40 {
		writeFile(t, filepath.Join(dir, fmt.Sprintf("small%02d", i)), text(1000))
		total += 1000
	}

	out, code := runTool(t, "--path", dir, "--exhaustive-sample")
	want := "Pre-compression size: " + prettyBytes(total)
	if code != 0 || !strings.Contains(out, want) {
		t.Errorf("exit %d, want %q in output:\n%s", code, want, out)
	}
}

func TestExcludedFilesAreNotReportedAsUnreadable(t *testing.T) {
	dir := t.TempDir()
	writeFile(t, filepath.Join(dir, "keep.dat"), text(SAMPLE_LEN))
	writeFile(t, filepath.Join(dir, "skip.log"), text(SAMPLE_LEN))
	writeFile(t, filepath.Join(dir, ".hidden"), text(SAMPLE_LEN))

	out, code := runTool(t, "--path", dir, "--exclude", "*.log", "--exclude-hidden")
	if code != 0 || strings.Contains(out, "could not be read") {
		t.Errorf("exit %d, excluded files reported as unreadable:\n%s", code, out)
	}
}

// Exclusion patterns apply to what is inside --path, not to --path itself.
func TestExclusionsDoNotApplyToTheRoot(t *testing.T) {
	root := filepath.Join(t.TempDir(), ".snapshots")
	if err := os.Mkdir(root, 0o755); err != nil {
		t.Fatal(err)
	}
	writeFile(t, filepath.Join(root, "data"), text(SAMPLE_LEN))

	out, code := runTool(t, "--path", root, "--exclude-hidden")
	if code != 0 {
		t.Errorf("exit %d:\n%s", code, out)
	}
}

// A link inside the tree must not pull in data from outside it, while a
// --path that is itself a link is still followed.
func TestSymlinksInsideTheTreeAreNotFollowed(t *testing.T) {
	outside := filepath.Join(t.TempDir(), "outside")
	writeFile(t, outside, text(4*SAMPLE_LEN))
	dir := t.TempDir()
	writeFile(t, filepath.Join(dir, "inside"), text(1000))
	if err := os.Symlink(outside, filepath.Join(dir, "link")); err != nil {
		t.Fatal(err)
	}
	rootLink := filepath.Join(t.TempDir(), "root")
	if err := os.Symlink(dir, rootLink); err != nil {
		t.Fatal(err)
	}

	for _, path := range []string{dir, rootLink} {
		out, code := runTool(t, "--path", path, "--exhaustive-sample")
		want := "Pre-compression size: " + prettyBytes(1000)
		if code != 0 || !strings.Contains(out, want) {
			t.Errorf("%s: exit %d, want %q in:\n%s", path, code, want, out)
		}
	}
}
