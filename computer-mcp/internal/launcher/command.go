package launcher

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"text/tabwriter"
)

// Usage is for people in a terminal.
const Usage = `VirDes gives an AI agent its own Linux desktop in Docker that you can watch and take over.

Add it to your agent as an MCP server with the command "virdes" and no arguments.

  virdes setup          check Docker and download the desktop image
  virdes list           show the desktops
  virdes view [NAME]    open a desktop in your browser, signed in
  virdes stop NAME      stop a desktop and keep its files
  virdes remove NAME    delete a desktop with everything in it
  virdes version

Settings, as environment variables of the MCP server:

  VIRDES_IDLE_STOP_SECONDS   stop an unused desktop after this time (900)
  VIRDES_MAX_DESKTOPS        how many may run at the same time (3)
  VIRDES_DOCKER              how to run Docker, such as "sudo -n docker" or "wsl.exe -d Ubuntu docker"
  VIRDES_IMAGE               another desktop image
  VIRDES_PASSWORD            ask for this password on the desktop page (none)
`

// IsTerminal says whether a person sits at the other end.
func IsTerminal(file *os.File) bool {
	info, err := file.Stat()
	return err == nil && info.Mode()&os.ModeCharDevice != 0
}

// Command runs one command of a person in a terminal.
func Command(ctx context.Context, config Config, arguments []string, input io.Reader, output io.Writer) error {
	command, names := arguments[0], arguments[1:]
	switch command {
	case "help", "-h", "--help":
		fmt.Fprint(output, Usage)
		return nil
	case "setup", "list", "view", "stop", "remove":
	default:
		return fmt.Errorf("unknown command %q; see virdes help", command)
	}
	docker, found, err := findDocker(ctx, thisHost())
	if err != nil {
		return err
	}
	if command == "setup" {
		return setup(ctx, docker, found, config, output)
	}
	all, err := docker.desktops(ctx)
	if err != nil {
		return err
	}
	if command == "list" {
		return list(all, output)
	}
	desktop, err := pick(all, command, names)
	if err != nil {
		return err
	}
	switch command {
	case "view":
		return view(ctx, docker, desktop, output)
	case "stop":
		// A person decides for themselves: no question about who uses it.
		if _, err := docker.Output(ctx, "stop", desktop.Name); err != nil {
			return err
		}
		fmt.Fprintf(output, "Stopped %s. Its files are kept.\n", desktop.Name)
		return nil
	}
	fmt.Fprintln(output, describe(desktop))
	if !confirm(input, output, fmt.Sprintf("Delete %s with all files, programs, and logins in it?", desktop.Name)) {
		return errors.New("nothing was deleted")
	}
	if _, err := docker.Output(ctx, "rm", "--force", "--volumes", desktop.Name); err != nil {
		return err
	}
	fmt.Fprintf(output, "Deleted %s.\n", desktop.Name)
	return nil
}

func setup(ctx context.Context, docker *Docker, found Runtime, config Config, output io.Writer) error {
	fmt.Fprintf(output, "Docker works: %s\n", found)
	if _, err := docker.Output(ctx, "image", "inspect", "--format", "{{.Id}}", config.Image); err != nil {
		fmt.Fprintf(output, "Downloading %s (about 770 MB)\n", config.Image)
		if err := docker.followPull(ctx, config.Image, output); err != nil {
			return fmt.Errorf("the image could not be downloaded: %w", err)
		}
	}
	fmt.Fprintf(output, "The image is ready: %s\nYour agent can use VirDes now.\n", config.Image)
	return nil
}

func list(all []Desktop, output io.Writer) error {
	if len(all) == 0 {
		fmt.Fprintln(output, "There are no desktops. Your agent starts one when it needs it.")
		return nil
	}
	table := tabwriter.NewWriter(output, 0, 0, 3, ' ', 0)
	fmt.Fprintln(table, "NAME\tSTATE\tFOLDER")
	for _, desktop := range all {
		state := "stopped " + ago(desktop.Finished)
		if desktop.Running {
			state = "running"
		}
		fmt.Fprintf(table, "%s\t%s\t%s\n", desktop.Name, state, desktop.Folder)
	}
	return table.Flush()
}

func pick(all []Desktop, command string, names []string) (Desktop, error) {
	if len(names) > 1 {
		return Desktop{}, fmt.Errorf("virdes %s takes one name", command)
	}
	if len(names) == 1 {
		for _, desktop := range all {
			if desktop.Name == names[0] {
				return desktop, nil
			}
		}
		return Desktop{}, fmt.Errorf("there is no desktop %q; see virdes list", names[0])
	}
	if command == "view" {
		var running []Desktop
		for _, desktop := range all {
			if desktop.Running {
				running = append(running, desktop)
			}
		}
		if len(running) == 1 {
			return running[0], nil
		}
		if len(running) == 0 {
			return Desktop{}, errors.New("no desktop runs; see virdes list, and add a name to start a stopped one")
		}
	}
	return Desktop{}, fmt.Errorf("which desktop? Add its name; see virdes list")
}

func view(ctx context.Context, docker *Docker, desktop Desktop, output io.Writer) error {
	if !desktop.Running {
		if _, err := docker.Output(ctx, "start", desktop.Name); err != nil {
			return err
		}
	}
	ready, cancel := context.WithTimeout(ctx, startWithin)
	defer cancel()
	desktop, err := docker.waitHealthy(ready, desktop.Name)
	if err != nil {
		return err
	}
	address, err := screenAddress(ctx, desktop)
	if err != nil {
		return err
	}
	if openBrowser(address) == nil {
		fmt.Fprintf(output, "Opened %s in your browser.\n", desktop.Name)
		return nil
	}
	if desktop.human == "" {
		fmt.Fprintf(output, "Open this address: %s\n", address)
		return nil
	}
	fmt.Fprintf(output, "Open this address within a minute. It works once and signs you in:\n%s\n", address)
	return nil
}
