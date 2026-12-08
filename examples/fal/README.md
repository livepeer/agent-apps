# Fal image generation example

Use a Livepeer Node that advertises `storyboard/fal-flux-schnell` in
`/discovery`. Configure `FAL_KEY` on the [standalone Fal runner](../../fal-app/README.md)
or set up the managed Fal app through the [runtime guide](../../runtime-app/README.md).

From this directory, run:

```sh
uv run app.py --node-url http://127.0.0.1:8935 'A blue cube on a white background'
```

The app generates one 256 × 256 image and prints JSON containing its URL. Add
`--signer-url` with your remote signer's URL if the Node requires payment.

Alternatively, with Python 3.12 or newer, install the dependencies and replace
`uv run app.py` with `python app.py` in the command above:

```sh
python -m pip install 'aiohttp>=3.9,<4' 'livepeer-gateway>=1.0.0,<2'
```
