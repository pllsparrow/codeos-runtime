package runner

import (
	"errors"
	"io"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"
)

func TestWaitDelayWithInheritedStdin(t *testing.T) {
	releaseReader, releaseWriter, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer releaseReader.Close()
	defer releaseWriter.Close()

	command := exec.Command(os.Args[0], "-test.run=^TestWaitDelayHelper$")
	command.Env = append(os.Environ(), "CODEOS_TEST_WAITDELAY=spawn", "GORACE=atexit_sleep_ms=0")
	command.ExtraFiles = []*os.File{releaseReader}
	// Nobody consumes stdin. Enough input to fill the pipe keeps the copy blocked.
	command.Stdin = strings.NewReader(strings.Repeat("x", 1<<20))
	command.Stderr = os.Stderr
	command.WaitDelay = outputDrainTimeout
	if err := command.Start(); err != nil {
		t.Fatal(err)
	}
	waitDone := make(chan error, 1)
	go func() { waitDone <- command.Wait() }()
	select {
	case err := <-waitDone:
		if !errors.Is(err, exec.ErrWaitDelay) || !command.ProcessState.Success() {
			t.Fatalf("Wait returned %v with state %v, want ErrWaitDelay after a successful exit", err, command.ProcessState)
		}
	case <-time.After(5 * time.Second):
		_ = command.Process.Kill()
		t.Fatal("Wait remained blocked while a descendant held stdin open")
	}
}

func TestWaitDelayHelper(t *testing.T) {
	switch os.Getenv("CODEOS_TEST_WAITDELAY") {
	case "spawn":
		release := os.NewFile(3, "release")
		defer release.Close()
		child := exec.Command(os.Args[0], "-test.run=^TestWaitDelayHelper$")
		child.Env = append(os.Environ(), "CODEOS_TEST_WAITDELAY=hold")
		child.Stdin = os.Stdin
		child.ExtraFiles = []*os.File{release}
		if err := child.Start(); err != nil {
			t.Fatal(err)
		}
		if err := child.Process.Release(); err != nil {
			t.Fatal(err)
		}
	case "hold":
		// The outer test closes this pipe on exit, including on a timeout.
		release := os.NewFile(3, "release")
		defer release.Close()
		if _, err := io.Copy(io.Discard, release); err != nil {
			t.Fatal(err)
		}
	}
}
