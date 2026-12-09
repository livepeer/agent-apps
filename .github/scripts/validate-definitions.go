package main

import (
	"fmt"
	"os"

	"github.com/livepeer/control-center/schema"
)

func main() {
	if len(os.Args) < 3 {
		fmt.Fprintln(os.Stderr, "usage: validate-definitions IMAGE TOML...")
		os.Exit(2)
	}
	image := os.Args[1]
	for _, path := range os.Args[2:] {
		if err := validate(path, image); err != nil {
			fmt.Fprintf(os.Stderr, "%s: %v\n", path, err)
			os.Exit(1)
		}
	}
}

func validate(path, image string) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	definition, err := schema.ParseTOML(data)
	if err != nil {
		return err
	}
	if definition.Container.Image != image {
		return fmt.Errorf("expected image %q, got %q", image, definition.Container.Image)
	}
	return schema.ValidatePolicy(definition, schema.Offchain)
}
