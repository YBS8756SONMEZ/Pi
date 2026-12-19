# Pi
General flow is capture + stake_reciver > uploader
Other codes are for testing or calibrating purposes
Stake is arduino code used for the custom stake design
Pi software flow: capture.py waits for the schedule or a capture request, then for each picture sets the LED band, moves the filter wheel through wheel_tmc.py when needed, sets exposure and gain, saves the frame and records it in metadata.json. When all pictures are saved it writes a READY file. uploader.py sends each READY folder to the backend with SHA-256 checksums and retries until the backend confirms. Full source is in the pi/ folder of the team repository.
