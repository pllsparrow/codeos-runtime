package runner

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSeedGoCacheCopiesPrivatelyWithoutModifyingSeed(t *testing.T) {
	seed, workspace := t.TempDir(), t.TempDir()
	directories := []string{".", "entries", "empty"}
	files := map[string]string{"README": "cache seed", "entries/archive": "compiled package"}
	for _, dir := range directories[1:] {
		if err := os.Mkdir(filepath.Join(seed, dir), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	for name, contents := range files {
		if err := os.WriteFile(filepath.Join(seed, name), []byte(contents), 0o444); err != nil {
			t.Fatal(err)
		}
	}
	for _, dir := range directories {
		path := filepath.Join(seed, dir)
		if err := os.Chmod(path, 0o555); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() {
			if err := os.Chmod(path, 0o700); err != nil {
				t.Error(err)
			}
		})
	}

	cache := filepath.Join(workspace, "cache")
	ownership := map[string][2]int{}
	chown := func(path string, uid, gid int) error {
		if _, seen := ownership[path]; seen {
			t.Errorf("ownership assigned twice for %q", path)
		}
		ownership[path] = [2]int{uid, gid}
		return nil
	}
	if err := seedGoCache(seed, workspace, chown); err != nil {
		t.Fatal(err)
	}
	if got, want := len(ownership), len(directories)+len(files); got != want {
		t.Fatalf("ownership assigned for %d entries, want %d", got, want)
	}
	wantOwner := [2]int{sandboxUID, sandboxGID}
	for _, dir := range directories {
		path := filepath.Join(cache, dir)
		if info, err := os.Stat(path); err != nil || !info.IsDir() || info.Mode().Perm()&0o200 == 0 {
			t.Fatalf("want a writable cache directory at %q, got %v (%v)", dir, info, err)
		}
		if got := ownership[path]; got != wantOwner {
			t.Errorf("owner for %q = %v, want %v", dir, got, wantOwner)
		}
		if info, err := os.Stat(filepath.Join(seed, dir)); err != nil || info.Mode().Perm() != 0o555 {
			t.Fatalf("seed directory %q should remain read-only, got %v (%v)", dir, info, err)
		}
	}
	for name, want := range files {
		path := filepath.Join(cache, name)
		if contents, err := os.ReadFile(path); err != nil || string(contents) != want {
			t.Fatalf("copy %q = %q (%v), want %q", name, contents, err, want)
		}
		if got := ownership[path]; got != wantOwner {
			t.Errorf("owner for %q = %v, want %v", name, got, wantOwner)
		}
		if err := os.WriteFile(path, []byte("workspace change"), 0o600); err != nil {
			t.Fatal(err)
		}
		seedPath := filepath.Join(seed, name)
		if contents, err := os.ReadFile(seedPath); err != nil || string(contents) != want {
			t.Fatalf("seed %q = %q (%v), want %q", name, contents, err, want)
		}
		if info, err := os.Stat(seedPath); err != nil || info.Mode().Perm() != 0o444 {
			t.Fatalf("seed file %q should remain read-only, got %v (%v)", name, info, err)
		}
	}
}

func TestSeedGoCachePropagatesMissingSeedError(t *testing.T) {
	workspace := t.TempDir()
	chown := func(string, int, int) error {
		t.Fatal("chown called for missing seed")
		return nil
	}
	err := seedGoCache(filepath.Join(workspace, "missing"), workspace, chown)
	if !errors.Is(err, os.ErrNotExist) || !strings.Contains(err.Error(), "copy standard-library cache") {
		t.Fatalf("got %v, want a cache copy error wrapping os.ErrNotExist", err)
	}
}

func TestSeedGoCacheRejectsSymlinksBeforeChown(t *testing.T) {
	seed, workspace := t.TempDir(), t.TempDir()
	if err := os.Symlink(seed, filepath.Join(seed, "link")); err != nil {
		t.Fatal(err)
	}
	chown := func(path string, _, _ int) error {
		if path != filepath.Join(workspace, "cache") {
			t.Errorf("chown attempted for %q", path)
		}
		return nil
	}
	if err := seedGoCache(seed, workspace, chown); err == nil || !strings.Contains(err.Error(), "unexpected symlink") {
		t.Fatalf("got %v, want a symlink error", err)
	}
}
