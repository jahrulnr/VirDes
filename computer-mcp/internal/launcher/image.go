package launcher

import (
	"bufio"
	"bytes"
	"context"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strings"
	"sync"
	"time"
)

// prepareImage makes sure that the image is on this computer. report receives
// one line about the download whenever something changes.
func (d *Docker) prepareImage(ctx context.Context, image string, report func(string)) error {
	if _, err := d.Output(ctx, "image", "inspect", "--format", "{{.Id}}", image); err == nil {
		return nil
	}
	if !strings.Contains(image, "/") {
		return fmt.Errorf("the image %s is not on this computer. Build it in the VirDes repository with `docker compose build`, or set VIRDES_IMAGE to a published version", image)
	}
	report("The desktop image is downloading (about 770 MB, only once).")
	progress := &pullProgress{report: report, layers: map[string]bool{}}
	process := exec.CommandContext(ctx, d.command[0], append(append([]string{}, d.command[1:]...), "pull", image)...)
	process.Env = os.Environ()
	process.Stdout, process.Stderr = progress, progress
	if err := process.Run(); err != nil {
		return fmt.Errorf("the image %s could not be downloaded: %s", image, progress.lastLine())
	}
	return nil
}

// pullProgress reads what docker pull prints when no terminal is attached: one
// line for each step of a layer.
type pullProgress struct {
	mu      sync.Mutex
	pending bytes.Buffer
	report  func(string)
	layers  map[string]bool // finished?
	last    string
}

func (p *pullProgress) Write(chunk []byte) (int, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.pending.Write(chunk)
	for {
		line, err := p.pending.ReadString('\n')
		if err == io.EOF {
			p.pending.WriteString(line)
			return len(chunk), nil
		}
		p.line(strings.TrimSpace(line))
	}
}

func (p *pullProgress) line(line string) {
	if line == "" {
		return
	}
	p.last = line
	layer, step, found := strings.Cut(line, ": ")
	if !found || strings.Contains(layer, " ") {
		return
	}
	switch step {
	case "Pulling fs layer":
		p.layers[layer] = false
	case "Pull complete", "Already exists":
		p.layers[layer] = true
	default:
		return
	}
	done := 0
	for _, finished := range p.layers {
		if finished {
			done++
		}
	}
	p.report(fmt.Sprintf("The desktop image is downloading (about 770 MB, only once): %d of %d parts are ready.", done, len(p.layers)))
}

func (p *pullProgress) lastLine() string {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.last
}

// followPull is for the terminal: it shows the lines as docker prints them.
func (d *Docker) followPull(ctx context.Context, image string, output io.Writer) error {
	process := exec.CommandContext(ctx, d.command[0], append(append([]string{}, d.command[1:]...), "pull", image)...)
	process.Stdout, process.Stderr = output, output
	return process.Run()
}

func confirm(input io.Reader, output io.Writer, question string) bool {
	fmt.Fprintf(output, "%s [y/N] ", question)
	answer, _ := bufio.NewReader(input).ReadString('\n')
	answer = strings.ToLower(strings.TrimSpace(answer))
	return answer == "y" || answer == "yes"
}

func ago(moment time.Time) string {
	passed := time.Since(moment).Round(time.Minute)
	switch {
	case passed < time.Minute:
		return "just now"
	case passed < 2*time.Hour:
		return fmt.Sprintf("%d min ago", int(passed.Minutes()))
	case passed < 48*time.Hour:
		return fmt.Sprintf("%d h ago", int(passed.Hours()))
	}
	return fmt.Sprintf("%d days ago", int(passed.Hours()/24))
}
